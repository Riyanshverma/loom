# Knowledge documents

A knowledge document is text an agent looks things up in: a runbook, a specification, a README. It is stored whole
in `loom.documents`, split into sections and windows in `loom.chunks`, and each chunk is embedded for search. A memory
is one claim under a key that Loom judges against its peers; a document is searched, outlined and cited by passage.
Put the document in knowledge and a short claim pointing at it in memory. A memory value over a couple of kilobytes
belongs here ([writing memories](./memory/writing.md)). A plan or a handoff for work in progress belongs in a session
brief or a task instead ([plans and handoffs](./plans-and-handoffs.md)).

## How do agents search documents beside their code?

Register a document source on the repository's trunk code namespace. Its synced documents
carry the repository's `repo:<id>` tag, so repository-scoped searches can retrieve its
runbooks and specifications. The source-sync worker must be enabled, and the caller must
be allowed to read that namespace. See [document sources](#document-sources) and
[repository scope in unified search](./unified-search.md#loom_search).

A repository's own Markdown files need no source. With
`code.repo.set_documents` the code ingest pass keeps one document for each selected file
in the same namespace, or in a collection the option names, at
`repo-doc:<repo id>:<path>`, tagged `source-kind:repo_file` and `repo:<id>`, with a link
to the code host or the documentation site, the date of the commit that last changed the
file and the date of the commit that added it (`source_created_at`). `knowledge.search`
reads them when `namespaces` names the namespace they are in, beside any collection the
call names. A [legal hold](memory/retention-and-erasure.md#legal-holds)
can keep the whole set (a `repository` target). See
[Markdown files as documents](code-index/repositories.md#markdown-files-as-documents).

This groups the repository's documents for retrieval. The
[memory-to-symbol links](../concepts/memory.md#memories-linked-to-code) track memories
against changing definitions; they do not turn every document into a symbol-linked memory.

### Searching a repository's documents

A collection can hold the documents of several repositories beside documents of its own.
Three filters of `knowledge.search` and `knowledge.list` narrow a call to one
repository's documents or a part of them:

- `tags: ["repo:<id>"]` keeps one repository's documents, by the id `code.repos` names in
  `documents.repo_id`.
- `tags: ["path:<directory>"]` keeps the documents under a directory, when the option
  writes [path facets](code-index/repositories.md#path-facets-and-creation-dates)
  (`path_tag_segments`). With `tags_every: true` beside `repo:<id>`, a call keeps one
  directory of one repository.
- `uri_prefix: ["repo-doc:<id>:docs/guides/"]` keeps the documents under one path of one
  repository, as a primary-key range rather than a filter after the read, since a
  document's address is `repo-doc:<id>:<path>`.

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/knowledge.search" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"acme","namespace":"col-handbook","agent":"docs","query":"rotate the signing key",
       "namespace_scope":"this","tags":["repo:f60ecdb16e","path:operations"],"tags_every":true}'
```

## How do agents connect a memory to a source document?

Store the full text with `knowledge.add` and put a short claim with its `source_uri` in
memory. The agent supplies that reference; a document and a memory remain separate records.
Use [unified search](./unified-search.md) to retrieve both, then `knowledge.get` or
`knowledge.outline` to open the cited document. A changed document needs its own update
with `knowledge.upsert`; the memory claim is revised separately through the
[memory write operations](./memory/writing.md).

For a claim your agent writes, `memory.set` accepts `source_resource_id` and
[`memory.provenance`](./memory/history-and-provenance.md#who-wrote-it-actor-and-source-class)
returns that pointer. The writer supplies it; storing it does not verify that the
document supports the claim.

The [knowledge factory walkthrough](../use-cases/knowledge-factory.md#run-a-knowledge-factory-walkthrough)
shows how to compare that pointer with the current runbook revision.

The [read-only Python walkthrough](https://github.com/ClickHouse/loom/blob/main/sdk/python/examples/README.md#fact_document_evidencepy)
retrieves an existing fact and a caller-selected document section, preserving the
returned provenance and passage fields for operator review. It makes no model call
and leaves support unevaluated.

[`loom decisions extract`](./tasks-and-decisions.md#extract-decisions-from-a-document)
is a separate operator command for decisions stated in a document. It checks quotations
against the document text, checks the claims with the configured model, and writes
decisions with a source reference of the form
`knowledge:<namespace>/<source_uri>#<section breadcrumb>`. It calls the model even in a
dry run. Open the cited document with `knowledge.get`, or select a section with
`knowledge.outline`.

[`memory.evidence`](./memory/history-and-provenance.md#evidence-which-turns-a-fact-came-from)
returns source conversation turns and consolidation lineage. Document search returns
passages with their own citations; a passage retrieved beside a memory does not by itself
establish that it supports the memory. The extractor's section reference does not add
document quotation spans to `memory.evidence`.

## What Loom does with a document

1. **Stores the text and, optionally, the original file.** `knowledge.add` takes
   `content` as a string plus a `source_uri`, which is the document's stable identity
   and the thing an agent cites. `original_bytes_b64` (with `original_filename` and
   `blob_content_type`) keeps the uploaded file beside the extracted text: a catalog row
   in `loom.document_blobs` addressed by its SHA-256, with the bytes in that row or in a
   bucket ([where originals are stored](#where-originals-are-stored)), so a person can
   download exactly what they uploaded.
2. **Chunks it on its structure.** The text is split on its headings and windowed
   inside each section. A window is sized in the serving embedder's tokens by the
   document's content class (prose, code, tables, chat, transcript or CJK text), its
   context included, so no window passes the embedder's input limit; consecutive
   windows overlap ([Chunking](../architecture/chunking.md)). A chat's or a meeting
   transcript's windows hold whole turns, so each starts and ends at a turn boundary
   ([turn-snapped windows](../architecture/chunking.md#turn-snapped-windows)). A
   document with no headings is windowed over its whole text. Headings follow
   CommonMark's block rules: `#` lines and a line over an underline of three or more
   `=` or `-` (a shorter one is text here), plus one-line `<h1>` to `<h6>`; a list
   item, a thematic break and any line inside a fenced code block or an HTML block are
   never headings.
3. **Indexes each chunk with its context.** A chunk's context is the title, the
   `description` and its heading breadcrumb ("Deploy > Rollback > Cloud"), and for a
   chat or a transcript the speakers it holds (`Speakers: Ana, Ben`), stored with the
   chunk. The vector is computed over the context prepended to the chunk text, and the
   lexical leg scores the context's words with the text's. The stored chunk text stays
   unchanged, so snippets read naturally, while both legs know where the passage sits:
   a "Refunds" section of the "Lantern handbook" matches a query naming Lantern, though
   the section never does.
4. **Serves it through search, outline and whole-document reads**, described below.

A fixed window can cut a procedure in half and embed the second half without its heading. Chunking on headings keeps
a section the unit of retrieval, and the breadcrumb tells a hit where it came from. Chunk sizes are uneven as a result.

### Source link and source date

`knowledge.add`, `knowledge.upsert`, each `knowledge.bulk_add` entry and
`knowledge.ingest` take two optional fields that say where a document came from:

| Field                | Value                                                                                   | Stored as                             |
| -------------------- | --------------------------------------------------------------------------------------- | ------------------------------------- |
| `source_link`        | An https link with a host and no user name, at most 2,048 characters                    | `metadata.source_link`                |
| `source_modified_at` | When the source last changed: ISO 8601 with an offset, from 1970-01-01 up to 2100-01-01 | `metadata.source_modified_at`, in UTC |

Loom stores the link and never fetches it. Both values are kept in the document's
`metadata`, which `knowledge.get` returns, and on each of its chunks. A link that is not
https, a time with no offset or outside the range, or a `metadata` that names either key
with another value than its field is refused (422) and nothing is written.

`knowledge.get` and each `knowledge.list` row answer both, as `source_link` and
`source_modified_at` (ISO 8601 in UTC), `null` for a document without one. A read checks
what is stored again: a link that is not https with a host and no user name, or a text
that is no such time, is answered as `null`, and `metadata` still shows what the document
holds. On `knowledge.list` a link or a date the document has comes with its row
whether `fields` names it or not; a row of a document without one carries its key only
when `fields` is unset or names it.

A write replaces a document's metadata whole, so an upsert that omits a field stores a
document without it: send the link and the date with every upsert of a document that
has them. `knowledge.update_metadata` has no field for either and keeps both, as do its
`reindex=true`, `loom rechunk`, `knowledge.move` and `knowledge.restore`.

A document a [source](#document-sources) syncs carries the same two keys: the item's
link at the store, when the store reports one a reader may open, and the time the item
last changed. They are `source_*` keys, so on a synced document they stay the sync's
(`SOURCE_METADATA_LOCKED`). A native source also stamps when the item was created and who
created it ([creation date and author](#creation-date-and-author)).

[The `dated_at` column](../architecture/clickhouse.md#the-final-write-rule) holds a
document's date: its `source_modified_at`, or its write time when it has none.

### Re-chunking stored documents

A stored document keeps the windows it was cut with after a window setting or the
embedder changes. `loom rechunk` cuts the stored text of a namespace's documents again
under the settings and the embedder in force. The deployment's operator runs it on the
server host ([maintenance](../operations/maintenance.md)):

```bash
loom settings set knowledge_window_tokens_prose 600
loom rechunk --org acme --namespace docs --source design-decks          # dry run
loom rechunk --org acme --namespace docs --source design-decks --apply
```

`--source NAME` reads the documents of one [source](#document-sources), in its mirror for
a mirrored source; `--source-uri URI` reads one document; with neither the command reads
every document of the namespace.

- A document is unchanged when its new cut gives the same embedding inputs, in order, as
  its live chunks hold under the serving model. It gets no embedding call and no write.
- A changed document is written again through `knowledge.upsert` with its stored text,
  title, description, tags and metadata, under the review route `internal:rechunk`. It
  keeps its author, its `source_class`, its access list, its hidden passages and, for a
  chat or a transcript, its turn map, and gets a new revision. It keeps its `ingested_at`
  too, the time its text was written. A window whose input did
  not change keeps its stored vector; only the others are embedded.
- A file `knowledge.ingest` stored from an upload is skipped and named under
  `to ingest again:`: its windows come from the file, and only a new `knowledge.ingest`
  of its original cuts or embeds it again, which after a change of `LOOM_EMBEDDING_MODEL`
  it needs before vector search finds it. A document a source synced from a file is cut
  again from its text.
- A document whose windows are unchanged keeps its chunks as they are, their noise
  labels included; `knowledge.update_metadata` with `reindex=true` writes one again.
- The run stops when the daily spend cap holds it, or cannot be read. The cap is read
  before the first page of 50 documents and again before each page that follows one that
  spent. It is the namespace's (`daily_cost_cap_usd`), and for a mirrored source the
  mirror's, where the run's spend is filed: with no cap of its own, the deployment's
  `default_daily_cost_cap_usd`, and none when that is 0. Run it again after the cap
  resets: the documents it rewrote read as unchanged and cost nothing. A `--source` run's
  spend is booked to the source, so the source's
  [spend on its catalogue card](observability/cost-and-usage.md#spend-per-source) counts
  it.

The command prints the documents it read, then the changed ones by content class: their
windows, the windows embedded again, the windows that kept their vector and the
embedding cost, then how long the run took:

```text
re-chunked source design-decks of acme/docs: 42 document(s), 3 unchanged, 1 uploaded file(s) skipped, 0 failed
class        documents  windows  re-embedded  reused  cost_usd
prose               38      705          240     465    0.0024
total               38      705          240     465    0.0024
took 84.2 s; model my-embedder
an uploaded file is cut from its original, not its stored text: ingest the original again to re-chunk it
  to ingest again: kb://decks/roadmap.pdf
```

A dry run prints the same table as an estimate, an upper bound: a write also reuses the
vector of a window another document of the namespace holds. `--json` prints the counts as
one object, the skipped uploads' addresses in `skipped_uploads`. The command exits 0 when
every document it read was unchanged, rewritten or a skipped upload, 1 when a document
failed (each is named under `failed:`), 2 when it refused to start (an unknown source, or
`--source` with `--source-uri`) and 3 when the spend cap held it.

## Operations

All operations are in the [knowledge group](../reference/operations.md#knowledge) of
the operations reference.

| Operation                        | Role   | Does                                                                                                                                                                                                                                                                                                |
| -------------------------------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `knowledge.add`                  | writer | Store one document and its chunks.                                                                                                                                                                                                                                                                  |
| `knowledge.bulk_add`             | writer | Store up to 500 documents in one call, each as `add` does; with `replace`, each replaces its document.                                                                                                                                                                                              |
| `knowledge.upsert`               | writer | Add or replace the document at a `source_uri`; earlier chunks are superseded.                                                                                                                                                                                                                       |
| `knowledge.search`               | viewer | Hybrid passage search (vector, BM25 and exact keys fused).                                                                                                                                                                                                                                          |
| `knowledge.get`                  | viewer | One document's full text and metadata by `source_uri`, or [a range of its lines or characters](#reading-ranges-and-pages); with `items`, [several documents in one call](#several-documents-in-one-call), at most `knowledge_fetch_max_items`.                                                      |
| `knowledge.list`                 | viewer | Documents of one or more namespaces in pages, by write time or by date, filterable by tag, date and URI prefix, or [a folder](#listing-a-folder).                                                                                                                                                   |
| `knowledge.grep`                 | viewer | Every line of the namespaces' documents that holds a literal string or matches an RE2 regex, in path and line order ([below](#grepping-lines)).                                                                                                                                                     |
| `knowledge.outline`              | viewer | A document's table of contents, and optionally one section's assembled text.                                                                                                                                                                                                                        |
| `knowledge.synthesize`           | viewer | Complete a task over whole documents, or calculate over datasets, with the LLM.                                                                                                                                                                                                                     |
| `knowledge.citations.check`      | viewer | Whether each quote is in the document revision it cites ([below](#checking-a-quote)).                                                                                                                                                                                                               |
| `knowledge.update_metadata`      | writer | Edit `title`, `description` or `tags`; `reindex=true` rewrites the chunks' context; `confirm` [clears a stale mark](./living-documents.md#confirming-a-section-still-holds); `check: false` keeps the document out of the [content checks](./living-documents.md#near-duplicates-and-size-budgets). |
| `knowledge.delete`               | writer | Supersede a document and its chunks.                                                                                                                                                                                                                                                                |
| `knowledge.bulk_delete`          | writer | The same for up to 500 `source_uris`.                                                                                                                                                                                                                                                               |
| `knowledge.restore`              | writer | Undo a delete: the document's last version and its chunks are live again.                                                                                                                                                                                                                           |
| `knowledge.reads`                | viewer | How often agents opened each document over the last `days` (1–30).                                                                                                                                                                                                                                  |
| `knowledge.inspect`              | viewer | A report on the namespace's documents ([below](#inspecting-a-namespaces-documents)).                                                                                                                                                                                                                |
| `knowledge.vector_search_status` | viewer | Each vector class's default method and, per scope, the method that serves, its index state and what each method costs ([document vector search method](document-vector-search.md)).                                                                                                                 |
| `knowledge.vector_search_set`    | admin  | Choose `exact`, `codes_first`, `hnsw` or `ivf` (or `brute_force`, `default`) for a class and scope, with a dry run that builds nothing.                                                                                                                                                             |
| `knowledge.dedup_list`           | admin  | Documents (and, optionally, chunks) of the namespace with identical content hashes.                                                                                                                                                                                                                 |
| `knowledge.dedup_resolve`        | admin  | Supersede one side of a duplicate pair.                                                                                                                                                                                                                                                             |
| `knowledge.ingest`               | writer | Extract an uploaded file and publish it as a document revision (a job).                                                                                                                                                                                                                             |
| `knowledge.ingest_status`        | viewer | A job's state, stage, coverage, warnings, failure and published revision.                                                                                                                                                                                                                           |
| `knowledge.ingest_cancel`        | writer | Stop a job before it publishes.                                                                                                                                                                                                                                                                     |
| `knowledge.ingest_retry`         | admin  | Run a failed job again from its stored upload ([below](#retrying-a-failed-job)).                                                                                                                                                                                                                    |
| `knowledge.formats`              | viewer | The formats an ingest reads, the names that select each, and the upload's limits.                                                                                                                                                                                                                   |
| `knowledge.gaps.list`            | admin  | Questions several users asked that nothing answered ([below](#knowledge-gaps)).                                                                                                                                                                                                                     |
| `knowledge.reports.submit`       | writer | Report a memory claim or document as wrong or outdated, or knowledge as missing ([below](#knowledge-reports)).                                                                                                                                                                                      |
| `knowledge.reports.get`          | viewer | One report, for its reporter or an admin.                                                                                                                                                                                                                                                           |
| `knowledge.reports.list`         | viewer | The report queue without anyone's words: every report for an admin, the caller's own for anyone else.                                                                                                                                                                                               |
| `knowledge.reports.update`       | admin  | Take, release, ask for evidence on, resolve, dismiss or reopen a report.                                                                                                                                                                                                                            |
| `knowledge.reports.evidence`     | writer | The reporter adds evidence references to their own report.                                                                                                                                                                                                                                          |

`knowledge.reads` is hidden from MCP: it is not listed, and
`loom_op` refuses it too; it is callable over HTTP and the SDKs. An agent reaches the
knowledge plane through
[`loom_search`](./unified-search.md), whose knowledge section is a `knowledge.search`.
`knowledge.search` is on no curated listing: an agent calls it through `loom_op`, and the
`all`, `readonly` and `assistant` toolsets list it. `knowledge.grep` is on no curated listing:
an agent calls it through `loom_op`, and the `assistant` toolset lists it. A document's
original file is served by `GET /v1/knowledge.download`
(`org`, `namespace`, `source_uri`, optional `inline`), a plain URL rather than a JSON
op so a browser download works; a document with no stored original downloads as
Markdown built from its text, and the `X-Loom-Download-Source` header says `blob` or
`text`.

A person protects a document from agents' changes with `knowledge.update_metadata`
`protected: true`, or every document under an address prefix with `namespace.register`
`protected_prefixes` ([protected documents](./living-documents.md#protected-documents)).

### Publishing a set of documents

A writer that publishes several documents as one set writes them as parts, then one
marker document. Each part is a `knowledge.add` tagged `publication:<id>`, sent with an
`Idempotency-Key` under the prefix `pub:<id>:` (over MCP, the `idempotency_key`
argument), so a part sent again after a lost answer is stored once and answers as it
did the first time. The marker, at `publication/<id>` and tagged the same way, holds in
its metadata the manifest: each part's name and digest and, for a document, its address,
document id and revision.

The reader rule: a set whose marker is missing is absent, and so is one whose part is
live at another revision than the manifest names. Parts without a marker stay in the
namespace and plain search returns them, so a reader that needs whole sets applies the
rule to its hits. The Python and TypeScript SDKs do both sides
([Python](../reference/python-sdk.md#publications),
[TypeScript](../reference/typescript-sdk.md#publications)). A changed set takes a new id.

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same
way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `knowledge.get` ([reference](../reference/operations/knowledge.md#knowledgeget)): in the
  dashboard, Library → a document, whose Turns list marks a bot's message;
  `loom docs cat`; `loom call knowledge.get`; over MCP, the `loom_fetch` tool. Each Slack
  turn says whether a person or a bot wrote it in `author_kind`; a meeting's turns, and
  the turns of a map written before author kinds were kept, answer an empty string. A
  discussion's participants carry their person address in `person`, the same across chat,
  meetings, trackers and mail for one reader: the oldest person record that reader can
  read among those holding the participant's verified identifiers
  ([one person address per reader](../architecture/entity-identity.md#one-person-address-per-reader)). The
  links its namespace's rules derive come with `links.derived`
  (`loom call knowledge.get source_uri=<uri> links.derived:=true`, or `loom_fetch` sent
  the field), and in the dashboard, Library → a document → **Links** → **Include
  derived** ([derived links](#derived-links)).
- `knowledge.ingest_retry` ([reference](../reference/operations/knowledge.md#knowledgeingest_retry)):
  in the dashboard, a failed upload's **Retry** in Add document, for a namespace admin;
  `loom call knowledge.ingest_retry --namespace <ns> ingestion_id=<id>`; over MCP, through
  `loom_op`. A failed row of a batch upload, and a failed upload of anyone else, shows
  the job's `ingestion_id` with **Copy** ([retrying a failed job](#retrying-a-failed-job)).
- `knowledge.catalog` ([reference](../reference/operations/knowledge.md#knowledgecatalog)):
  in the dashboard, Library → Sources → Catalogue; `loom sources catalog`, with `--lint`
  for a card's findings; over MCP, through `loom_op`. Each card shows a mirrored source's
  items as its copies' access lists allow ([catalogue](#catalogue)).
- `knowledge.composite.set` ([reference](../reference/operations/knowledge.md#knowledgecompositeset)):
  in the dashboard, Library → Sources → Catalogue → **Add from file**, for a namespace
  admin; `loom call knowledge.composite.set --data @composite.json`, with `dry_run=true`
  to check it; over MCP, through `loom_op` ([composite reads](#composite-reads)).
- `knowledge.composite.list` ([reference](../reference/operations/knowledge.md#knowledgecompositelist)):
  in the dashboard, Library → Sources → Catalogue, Composite reads;
  `loom call knowledge.composite.list`; over MCP, through `loom_op`.
- `knowledge.composite.approve` ([reference](../reference/operations/knowledge.md#knowledgecompositeapprove)):
  in the dashboard, Library → Sources → Catalogue → **Approve**;
  `loom call knowledge.composite.approve name=<name> digest=<digest>`. Not served over
  MCP: only a person approves.
- `knowledge.composite.remove` ([reference](../reference/operations/knowledge.md#knowledgecompositeremove)):
  in the dashboard, Library → Sources → Catalogue, **Discard this version** on a pending
  version and **Remove** on the name; `loom call knowledge.composite.remove`; over MCP,
  through `loom_op`.
- `knowledge.access.explain` ([reference](../reference/operations/knowledge.md#knowledgeaccessexplain)):
  a namespace admin asks why a person can or cannot read one item of the namespace's
  shared sources, and a platform admin of any item: in the dashboard, Library → Sources →
  a source's details → Access → **Explain access**; with
  `loom call knowledge.access.explain item=<address> principal=<email>`; over MCP, through
  `loom_op`. The answer is reason codes only, and the dashboard shows nothing else of it
  ([explaining access](../architecture/access-lists.md#explaining-access)). An item that
  reads leave out admits nobody and answers `copy_withheld`: its source's connection went
  unverified past the bound
  ([unverified copies](../architecture/document-sources.md#copies-of-a-connection-nobody-verified)),
  a switch to `access: mirrored` left it in the namespace until it is retired, its
  source is set to withhold and its deletion clock is past its bound
  ([a source past its deletion bound](../architecture/document-sources.md#a-source-past-its-deletion-bound)),
  or it is any mirrored copy while sign-in is off, or a connected or crawl source's copy
  while `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is off.
- `collection.settings_set` ([reference](../reference/operations/collection.md#collectionsettings_set)):
  in the dashboard, Library → a collection's menu → Settings…, on the General (archive) and
  Governance (attribution opt-out, decision categories) tabs;
  `loom call collection.settings_set`; over MCP, through `loom_op`. It sets a collection's
  archive ([archived sources](#archived-sources)), its
  [attribution opt-out](namespaces-and-sharing.md#attribution-opt-out) and its
  [decision categories](#a-conversations-decisions).
- `person.alias_add` ([reference](../reference/operations/person.md#personalias_add)):
  in the dashboard, Users → a person → Aliases, where an org admin enters an alias;
  `loom call person.alias_add` ([a person's email aliases](#a-persons-email-aliases)).
  Not served over MCP: an org admin decides who a person is, outside the chat.
- `person.alias_remove` ([reference](../reference/operations/person.md#personalias_remove)):
  in the dashboard, Users → a person → Aliases; `loom call person.alias_remove`. Not
  served over MCP, as the add.
- `person.alias_confirm` ([reference](../reference/operations/person.md#personalias_confirm)):
  in the dashboard, Settings → Connected accounts → Your email aliases, where the person
  presses **Confirm** and signs in with the alias. `loom call person.alias_confirm`
  answers only the ticket that starts the proof, from the person's own sign-in session,
  and finishes nothing. Not served over MCP: only the person proves an alias.
- `org.set_identity_source` ([reference](../reference/operations/org.md#orgset_identity_source)):
  in the dashboard, Settings → Identity → Org identity source, where an org admin sets or
  clears the org's identity source; `loom call org.set_identity_source` from the org
  admin's own sign-in. Not served over MCP: an org admin decides whose directory every
  source declaring org group evidence trusts ([org identity source](#org-identity-source)).
- `org.identity_source` ([reference](../reference/operations/org.md#orgidentity_source)):
  in the dashboard, Settings → Identity → Org identity source;
  `loom call org.identity_source`. It answers the designated source, when its last
  complete turn started, and its `kept_out`, `depth_cut` and `cycle_cut`. Not served over
  MCP: it is a read of what the org trusts, hidden with its write.
- `knowledge.source.worker.put_identities` ([reference](../reference/operations/knowledge.md#knowledgesourceworkerput_identities)):
  the worker package sends a source's users and groups with it in an identity turn;
  `loom call knowledge.source.worker.put_identities` with the worker subject's token;
  over MCP, through `loom_op`, as `knowledge.source.worker.put`. Not in the dashboard:
  no person sends them ([identity turns](#identity-turns)).
- `knowledge.source.worker.renew` ([reference](../reference/operations/knowledge.md#knowledgesourceworkerrenew)):
  the worker package calls it while a turn's reader holds a page;
  `loom call knowledge.source.worker.renew`; over MCP, through `loom_op`. Not in the
  dashboard: no person renews a turn's share ([turns](#turns)).
- `knowledge.source.worker.put_batch` ([reference](../reference/operations/knowledge.md#knowledgesourceworkerput_batch)):
  a worker subject calls it inside a turn to upload up to 500 documents at once;
  `loom call knowledge.source.worker.put_batch`; over MCP, through `loom_op`. Not in the
  dashboard: no person uploads a turn's documents ([turns](#turns)).
- `knowledge.source.add` ([reference](../reference/operations/knowledge.md#knowledgesourceadd)):
  in the dashboard, Add a source; `loom knowledge source add`; `loom call knowledge.source.add`.
  Not served over MCP: its input carries a credential. A Slack source's private channels
  are chosen in the dashboard's **Private channels** section, shown where the deployment
  allows them and the namespace is restricted, or with
  `loom knowledge source add --private-channels members|namespace [--audience-attested]`
  ([private channels](../guides/slack-channels.md#private-channels)). A tracker source's
  private teams are chosen in the dashboard's **Private teams** choice, whose members
  option is shown where the deployment offers it, or with the `private_teams` kind
  option. The attestation that namespace access needs is the statement ticked under that
  choice, or `loom knowledge source add --private-teams-attested`
  ([syncing a tracker's teams](#syncing-a-trackers-teams)).
- `knowledge.source.held` ([reference](../reference/operations/knowledge.md#knowledgesourceheld)):
  in the dashboard, the Document sources page, where a source's **Held (N)** link (or
  **Held values…** in a mirrored source's row menu) lists each held value masked and
  releases or purges it; `loom sources held` (the SDK CLI). Not served over MCP: only a
  namespace admin lets a credential back in ([held values](#held-values)).
- `knowledge.source.update` ([reference](../reference/operations/knowledge.md#knowledgesourceupdate)):
  in the dashboard, a source's Edit items, which also changes a Slack source's backfill
  window; `loom knowledge source update`; `loom call knowledge.source.update`. Over MCP an
  update that sends `confirm_channels`, `members_notified` or a new `optout_reaction` is
  refused: only a person gives them.
- A `notion` source's workspace item and its exclusions (`workspace`, `exclude_data_source`,
  `exclude_creator` on `knowledge.source.add` and `update`): in the dashboard, Add a
  source's **Workspace: everything shared with the integration** switch with its
  **Excluded data sources** and **Excluded creators** lists, and the same lists in Edit
  items; `loom knowledge source add --item workspace`, with
  `--exclude-data-source <id or link>` and `--item exclude_creator:<id>`, and `update`
  with the same flags or `--remove-item`; `loom call knowledge.source.add`. Its traversal
  shows in `knowledge.source.inspect`'s `sync.traversal`
  ([a page store's workspace](#a-page-stores-workspace)).
- A `notion` source's unshare bound (`kind_options.unshare_bound_s` on
  `knowledge.source.add` and `.update`): in the dashboard, its Edit items' **Unshare bound**
  in hours and minutes; `loom knowledge source add` or `update` with
  `--kind-option unshare_bound_s=<seconds>`; `loom call knowledge.source.update`; over MCP,
  through `loom_op`. Its id pass shows in
  `knowledge.source.inspect`'s `sync.unshare`, printed by `loom knowledge source inspect`
  ([a page store's unshare bound](#a-page-stores-unshare-bound)).
- A source's declared upstream rate (`rate_budget` on `knowledge.source.add` and
  `update`): in the dashboard, a source's **Rate…** in its row menu, and the declared
  rate field of **Edit assignment** for a source assigned to a worker;
  `loom knowledge source add` or `update` with `--declared-rps`, `--burst`, `--class-rps`
  and `--no-rate-budget`; `loom call knowledge.source.update`. Its `rate` shows in the
  Library's Rate column, `loom knowledge source inspect` and `knowledge.catalog`
  ([a source's upstream rate](#a-sources-upstream-rate)).
- A source's unresolvable schemes (`profile.unresolvable_schemes` on
  `knowledge.source.add` and `update`): in the dashboard, a source's details → Content →
  Link profile → **Unresolvable schemes**, for a namespace administrator;
  `loom call knowledge.source.update` with `profile`; over MCP, an update through
  `loom_op`. Links to those schemes are counted apart and never looked up
  ([unresolvable schemes](../guides/source-profiles.md#unresolvable-schemes)).
- A source's environment tier (`tier` and `tier_override_reason` on
  `knowledge.source.add` and `update`, answered with `tier_check`; `tier` and
  `tier_check` on `knowledge.source.list` and `knowledge.source.inspect`): in the
  dashboard, the **Environment tier** of Add a source, and the source's details, whose Access section
  changes the tier for a namespace admin; `loom knowledge source add` or `update` with
  `--tier` (`update --tier inherit` takes the deployment's) and `--tier-override-reason`,
  and `loom knowledge source list` prints a `TIER` line for a source whose sync the
  mismatch stopped; `loom call knowledge.source.update`. Over MCP an update that sends
  `tier_override_reason` is refused: only a namespace admin, a person, gives it
  ([environment tiers](../architecture/security.md#environment-tiers)).
- A source's unfurl option (`unfurl` on `knowledge.source.update`, answered by
  `knowledge.source.inspect`; the last sync turn's counts in `sync.unfurl` on
  `knowledge.source.list` and `.inspect`; the quoted sections in `unfurled` on
  `knowledge.get`): in the dashboard, the source's details, **Unfurl links** with
  **Edit…**; `loom knowledge source update` with `--unfurl-host`,
  `--unfurl-per-item`, `--unfurl-timeout-s`, `--unfurl-max-chars`, `--unfurl-key-pattern`,
  `--no-unfurl-key-patterns` and `--no-unfurl`, and `loom knowledge source inspect` prints it;
  `loom call knowledge.source.update`. Over MCP an update that names hosts is refused:
  only a namespace admin, a person, chooses them; turning it off is not
  ([unfurling links](#unfurling-links-to-allowlisted-hosts)).
- A Drive source's rolling window (`kind_options.rolling_days` and `rolling_rederive` on
  `knowledge.source.update`): in the dashboard, a shared Drive source's Edit items, with
  **Rolling window (days)** and **Re-derive copies within the window**;
  `loom knowledge source update --rolling-days N` and
  `--kind-option rolling_rederive=false`; `loom call knowledge.source.update`; over MCP,
  through `loom_op`. For a shared Drive source in its namespace,
  `loom knowledge source list` prints its window, re-derived count, oldest copy's age and
  copies removed unrederived (`sync.max_derived_age_s` and `sync.purged_unrederived` on
  `knowledge.source.list` and `.inspect`), and the dashboard's source details show them
  as **Copy age**. A connected, crawl or mirrored Drive source shows only its sync status,
  and its details show the defaults it keeps; the governance pass's WARNING log line names
  any such source whose copies are overdue
  ([rolling Drive sources](#rolling-drive-sources)).
- A GitHub source of a repository's issues:
  `loom knowledge source add --kind github --item repository:<owner>/<name>`
  with `--app-id <id> --installation-id <n> --app-key-file <file>`, the three App flags
  making the credential (`--credential-file` takes the same JSON);
  `loom knowledge source update --item repository:<owner>/<name>` and
  `--remove-item repository:<owner>/<name>`; `loom call knowledge.source.add`. A private
  repository needs `--private-repositories-attested`, a person's statement that the
  namespace's readers are its intended audience, which MCP refuses. It covers the
  private repositories the source holds when it is given, so one added or made private
  later needs it again. In the dashboard, Library → Sources → Add a source → GitHub
  issues takes the App's id, the installation's id and its private key (pasted or read
  from a file), the repositories, and under Filters the labels and logins to leave out;
  a repository's description is set afterwards on the source's card (Edit card…).
  Check answers a checklist (credential, permissions, repositories, private
  repositories, issues and the source's mode) whose refused line keeps Add off, and a
  private repository needs the statement ticked before Add. Edit items adds a
  repository by name, and asks for the statement when the update is refused for a
  private one. `knowledge.source.check` answers the same checklist in `checks`. A
  repository's pull requests are read only when its item sets `pulls`: the
  **Pull requests** switch of the add form or of Edit items, or the held item with
  `pulls` set in `add_items` or `--item-json`, such as
  `--item-json '{"type":"repository","id":"acme/api","owner":"acme","name":"api","ignore_labels":["wontfix"],"pulls":true}'`.
  An added item replaces the held item of its repository, so it carries the whole item
  as `loom knowledge source list` shows it, its ignore lists included: a field left out
  is dropped. With `pulls`, the App needs `pull_requests: read`, without which Check
  refuses the permissions line and a sync turn reports the repository's pull requests as
  `missing_permission`, keeping those already stored. Without `pulls`, the repository's
  stored pull requests are retired. A pull request's facets `state`, `merged_at`,
  `base_ref`, `head_ref` and `merge_commit` come from the kind's default rules, and a
  search's `facets` and `facet_counts` take them as they take a profile's own. The
  Library lists the source; each repository's state, its pull requests' included
  (`pulls_status`, `pull_documents`, `backfill_stamp`), is in the `repositories` sync
  block of `knowledge.source.list` and `knowledge.source.inspect`, in
  `loom knowledge source inspect` and in the source's details under **Repositories**,
  and `ops.incidents` names the repositories of a failing source that could not be
  read. A listing page that GitHub keeps failing with
  a server error or no answer, asked again at smaller sizes
  (`LOOM_KNOWLEDGE_PAGE_SIZE_FLOOR`, `LOOM_KNOWLEDGE_PAGE_RETRIES`), leaves its
  repository stuck there (`stuck_since`, `stuck_size`): the CLI prints `stuck` and the
  `sync-now` command to run once the outage ends, and the details show **Stuck** with
  what to do. An issue is retired once its own lookup answers it deleted or moved to
  another repository, once an ignore list leaves it out, or once its repository leaves
  the items or the installation, and a pull request once an ignore list leaves it out,
  its item no longer sets `pulls` or its repository leaves; an issue or pull request a
  failing or rate-limited read left out stays
  ([a GitHub source](../architecture/document-sources.md#a-github-source)). Its items
  link without a profile: a pull request, open or merged, to the issues it closes and
  an issue to those pull requests, under one strong `fixes` link, an issue closed as a
  duplicate to the item kept (`duplicate_of`), and an item to each commit it names by
  its full hash, which reaches the pull request holding that commit, since each pull
  request's commits, up to `LOOM_KNOWLEDGE_CHANGE_ALIAS_COMMITS_MAX` (50), are aliases
  of it, and an item on a board the source selects to that board, under `member_of`
  ([boards](#boards)). Backport rules in its profile link a pull request to the original
  it carries (`backport_of`): Library → Sources → the source's details → **Content** →
  **Link profile** → **Backport rules**. An issue's links follow its facts at its next
  change ([a GitHub source's links](../guides/source-profiles.md#a-github-sources-links)).
- A tracker source of teams:
  `loom knowledge source add --kind linear --item team:<key> --include issues,projects`
  with `--credential-file <file>`, or `--item workspace` for every team the key sees;
  `loom knowledge source update --item team:<key> --include <sets>` and
  `--remove-item team:<key>`; `loom call knowledge.source.add`. In the dashboard,
  Library → Sources → Add a source → Linear → Teams or Whole workspace, where customer
  requests are offered only on a restricted namespace; Edit items changes each team's
  data sets, and the source's details list its teams
  ([a tracker's teams](#syncing-a-trackers-teams)).
- A tracker source read with an app's client credentials:
  `loom knowledge source add --kind linear --credential-file <file>` or
  `loom knowledge source rotate --credential-file <file>`, the file holding
  `{"client_id", "client_secret"}`; `loom call knowledge.source.add` and
  `knowledge.source.rotate`, and `knowledge.source.check`, which mints the app's token to
  read. In the dashboard, Add a source → Linear → Credential → App client credentials.
  Not served over MCP: add and rotate carry a credential ([a tracker app's
  credentials](#a-tracker-apps-client-credentials)).
- A Slack source's follow item: `loom knowledge source add --item-json` or
  `loom knowledge source update --item-json` with
  `{"type": "follow", "include": [...], "exclude": [...]}`, which takes no attestation;
  `loom knowledge source list` counts the channels waiting for their notice, and
  `loom knowledge source inspect` names them and prints the
  `loom knowledge source update --confirm-channel <id> --notice-sha256 <hex> --members-notified`
  command that starts reading them once the notice is posted in each. In the dashboard,
  Add a source and Edit items have a Follow channels switch with its patterns, and the
  source's details list the channels waiting for their notice to an admin, who confirms
  them there; `loom worklist --kind channel_pending_notice` lists them too. Over MCP a
  confirmation is refused, and the refusal names the dashboard place and the
  `loom knowledge source update --confirm-channel` command.
- A Slack source's propose item: `loom knowledge source add --item-json` or
  `loom knowledge source update --item-json` with
  `{"type": "propose", "include": [...], "exclude": [...]}`, which takes no attestation
  and joins no channel; `loom knowledge source list` counts the channels it offered and
  the confirmed ones awaiting the app or a place under the follow limit, and
  `loom knowledge source inspect` names them with the same `--confirm-channel` command,
  then the step left once each is confirmed: a person adds the app to the channel, and
  the next sync reads it. In the dashboard, Add a source and Edit items have a Propose
  channels by name switch, and the source's details list the offers to an admin beside
  the channels waiting for their notice; `loom worklist --kind channel_proposed` lists
  them too
  ([propose channels by name](../guides/slack-channels.md#propose-channels-by-name)).
- `knowledge.source.set_retention` ([reference](../reference/operations/knowledge.md#knowledgesourceset_retention)):
  in the dashboard, a source's Privacy and retention… → Retention;
  `loom sources retention --name <source> --retention-days 365 --retention-scope all`,
  or `loom call knowledge.source.set_retention`. A GitHub source takes retention once every
  replica runs the build that applies it, counted from each issue's last change. Not served
  over MCP: only a person sets how long a source's documents are kept.
- `knowledge.source.set_rules` ([reference](../reference/operations/knowledge.md#knowledgesourceset_rules)):
  in the dashboard, a document's Exclude from its source… → Delete for good now on the
  Documents page, or a source's Privacy and retention… → Exclusion rules;
  `loom sources rules add --name <source> --document <address> --reason privacy`, or one of
  `--author`, `--non-human`, `--label`, `--container`, `--path-prefix` and `--min-length`
  for a rule on who wrote an item, its labels, where it lives, its path or its length;
  `loom call knowledge.source.set_rules`. Not served over MCP: only a person sets these rules.
- `knowledge.source.import_archive` ([reference](../reference/operations/knowledge.md#knowledgesourceimport_archive)):
  a namespace admin imports a chat source's workspace export and confirms the import with
  `loom knowledge source import-archive`, which uploads the export in parts, records the dry
  run job, prints its preview and confirms it by the source's name; the same command picks up
  a job started earlier (`--job`), cancels one (`--cancel`) or undoes one (`--undo`). An undo
  of a finished import counts the documents it wrote that nothing has written since
  (`undo_job` with `dry_run`), and its confirm by the source's name and the undo dry run's
  `preview_sha256` retires them, restorably; `knowledge.source.inspect` shows the source's
  jobs to its namespace's admins. In the dashboard a namespace admin follows, cancels or
  undoes a job: Library → Sources, the source's Jobs section; the dashboard does not import
  or confirm one. Not served over MCP: a person decides what history a source takes in.
- `knowledge.source.list` ([reference](../reference/operations/knowledge.md#knowledgesourcelist)):
  in the dashboard, the Sources section of the Documents page; `loom knowledge source list`, or
  `loom call knowledge.source.list`; over MCP through `loom_op`. An assigned source's entry
  carries the options its reader reported as `reader_options`
  ([the reader's report](#the-readers-report)). To a namespace admin each extractor
  carries its audit's `serving`, `labels`, `lower_bound` and `labels_to_promote`. A namespace
  admin adds each source's report of unresolved references, the links whose target no
  namespace the admin reads holds, by relation, scheme and container, with
  `loom call knowledge.source.list unresolved=true`
  ([unresolved references](../architecture/links.md#coverage-unresolved-references)).
- `knowledge.source.list_org` ([reference](../reference/operations/knowledge.md#knowledgesourcelist_org)):
  in the dashboard, Health → Sources; `loom call knowledge.source.list_org`. Not served over
  MCP: an agent reads one namespace's sources with `knowledge.source.list`
  ([every source's health](#every-sources-health)).
- `knowledge.links.audit` ([reference](../reference/operations/knowledge.md#knowledgelinksaudit)):
  a namespace admin labels samples of a source extractor's links in the dashboard, Review
  queue → Link audits, opened from an extractor's **Audit links** in a source's details →
  **Content** or from an `extractor_audit_due` worklist entry;
  `loom call knowledge.links.audit`. Not served over MCP: a person grades the links an
  agent reads, so over HTTP `sample` and `label` refuse anyone but a person (403
  `person_only`), and `status`, which answers counts, the interval and the serving state,
  no item text, takes any namespace admin's token ([link profiles](#link-profiles)).
- `knowledge.source.inspect` ([reference](../reference/operations/knowledge.md#knowledgesourceinspect)):
  in the dashboard, a source's row opens its details, and **Edit assignment** reads an
  assigned source; `loom call knowledge.source.inspect`; over MCP through `loom_op`.
- A Slack source's channels as `knowledge.source.list`, `inspect` and `update` show them to
  each caller ([channels per viewer](#channels-per-viewer)): in the dashboard, a source's
  details → Coverage, the source's access list state in words, then each channel with the
  copies its viewer may read and how its members were read;
  `loom knowledge source inspect`, whose channel rows end with the count, the listing
  state and the members read; over MCP through `loom_op`, which answers what the op
  answers the same caller over HTTP.
- `knowledge.source.locate` ([reference](../reference/operations/knowledge.md#knowledgesourcelocate)):
  a namespace admin pastes links or stored addresses and reads, for each document they
  name, its source, its state (`indexed`, `excluded`, `retired`, `pending`, `withheld` or
  `not_seen`), why, and the person erasures that keep it out, each that keeps the
  document out whole with **Let a document back in…**
  ([let one document back in](memory/retention-and-erasure.md#words-kept-out-after-erasures)):
  in the dashboard, a source's details → Coverage → **Check a link**;
  `loom knowledge source locate`; `loom call knowledge.source.locate`; over MCP, through
  `loom_op`. It reads stored state only and calls no upstream
  ([check a link](../architecture/document-sources.md#check-a-link)).
- `knowledge.source.remove` ([reference](../reference/operations/knowledge.md#knowledgesourceremove)):
  in the dashboard, a source's Retire… with **Remove its documents for good**;
  `loom knowledge source remove --delete-documents --reason privacy`;
  `loom call knowledge.source.remove`. Served over MCP without `delete_documents`: a call
  that sends it is refused (`OP_NOT_ON_MCP`), since only a person removes a source's
  documents for good.
- `live.catalogue.confirm` ([reference](../reference/operations/live.md#livecatalogueconfirm)):
  a namespace admin confirms a held catalogue partition in the dashboard, Library → Sources →
  Live → a source → **Confirm**, or with `loom live catalogue confirm`, which prints the
  preview first. Not served over MCP: only a person confirms a hold
  ([a held partition](#a-held-partition)).

## Document sources

A namespace's admins register the document sources Loom pulls the namespace's documents
from, and a person named as writer or admin on the namespace itself registers sources
from their own connected account. A grant held through a group, or on a collection above
the place, lets a person write there but is not that standing: a connected source runs
only while its owner holds a grant in their own name on the place, so `add` answers
`CONNECTION_UNAVAILABLE` until an admin of the place names them. A source lives
on the namespace its documents live in, so whoever reads the namespace sees where its
documents come from; only its admins and each connected source's owner change that. Any
shared namespace can hold sources: a team's, a shared collection, or a repository's trunk
code namespace, whose sources' documents also carry the repository's `repo:<id>` tag so
the repository's documentation legs read them. Five kinds are served: `gdrive`, a shared
folder of docs, slides, spreadsheets, PDFs, `.pptx` decks, `.docx` documents, `.xlsx`
workbooks and Markdown, text, CSV and HTML files, read with a service account the folders
are shared to read-only, whose credential is the account's JSON key;
`linear`, the documents of a project tracker's projects, or its teams' issues with their
comments, projects, project updates and documents ([a tracker's
teams](#syncing-a-trackers-teams)), read with a read-only API key of an account that sees
them or with an app's client credentials ([a tracker app's
credentials](#a-tracker-apps-client-credentials)); `notion`, a page store's pages and
databases, read with
an integration that has read content access and that the pages and databases are shared
with, whose credential is the integration's token; `recording`, the transcripts of a
meeting store's recordings ([recordings](#a-recording-source)); and `slack`, named public
channels of a Slack workspace, read with the bot token of an internal app
([Slack channels](#a-slack-source)). The
`knowledge_source_sync` worker pulls each source's files into the namespace's documents
([syncing](#syncing-a-source)); `list` says whether this deployment runs it (`enabled`,
`LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED`, off by default).
`LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED=false` turns off the two operations that take
a member's source credential: `add` and `rotate` then answer `SELF_SERVICE_OFF` before any
probe or write, the other source operations still answer, `list` says so (`self_service`),
and the dashboard offers neither. Connected accounts are governed separately: while a
provider's OAuth client is set (`LOOM_CONNECT_GDRIVE_CLIENT_ID`,
`LOOM_CONNECT_NOTION_CLIENT_ID`, `LOOM_CONNECT_LINEAR_CLIENT_ID`), a member can still
connect an account, and its callback stores the account's refresh token. Leave a
provider's client id empty to keep its connections off. The design of connected accounts
and access that follows the store's permissions is in [document
sources](../architecture/document-sources.md).

Open **Settings → Connected accounts** to connect your Google Drive, Notion or Linear
account. Choose **Connect**, complete the provider's consent screen, and return to the
dashboard to see its status. An account email appears only when the provider supplies
one. **Reconnect** and **Disconnect** each ask for confirmation: both stop your document
sources that use that connection and retire their imported copies, so add the sources
again after reconnecting. A connection that is stored but cannot be used now shows as Not
usable and offers Disconnect, and Reconnect where the provider is configured, since
connecting again replaces it the same way. Connections belong to your signed-in account
in the current organization, independently of the namespace selected in the dashboard.
The deployment must have that provider's OAuth application configured. Only a single
sign-on sign-in can connect accounts: a connection holds a credential to another service, a
password sign-in is a one-year token with no revocable sign-in session, and a minted token
is no sign-in at all. With either, the page says to sign out and sign in with single
sign-on, or, where the sign-in page offers none, to ask an admin to set it up as [single
sign-on](../operations/sso.md) describes.

[`connection.list`](../reference/operations/connection.md#connectionlist) returns a
`connect_url` that opens this page on the named provider. Browser consent returns to the
page without OAuth parameters. API clients receive the JSON callback result unless
their HTTP `Accept` header prefers `text/html` over `application/json`.

`loom connect google`, `loom connect notion` and `loom connect linear` print the
server's dashboard link for your account. They use the session from `loom login`;
`--profile` selects another session and `--server` selects a server. Open the link,
sign in to the dashboard as the intended account owner, and choose Connect or Reconnect.
Consent completes in that browser. `google` selects the `gdrive` source kind. The command
does not wait for consent or report that the account is connected.

On the dashboard, an opened repository on the Repositories page shows its sources under
Sources, and the Documents page's **Sources** button, in the header's actions and counting them
(its icon alone on a phone), opens the sources of the shared namespace or collection in
view below the header, so a closed list takes no room from the rows. Both show each
source's kind, last sync and counts, to anyone who reads the namespace (or the
repository). The Documents page's button shows once the list answers; on a place that takes no
new source (a person's own, or an inactive one) its list offers no Add, and it shows only
while the place still holds a source; a reader who cannot add one sees no button on a
place that holds none, nor when the list cannot be read, where a caller who can add a
source sees the error. The table's role is the one each op needs: a shared-credential
source also needs the namespace's admin, and a connected one its owner, or that admin for
check, sync and retire. A caller with it gets the verbs: Add a source, Edit items, Check,
Sync now, Rotate credential and Retire. A writer gets them for the sources they added
from their own connected account, without Rotate credential, and with Manage connection,
which opens their connected account: reconnecting it retires the sources that use it. A
namespace admin can also check, sync and retire those. Add a source takes a name, a kind
and the account: your connected account, where you can use one, a shared credential for
an admin, or, for an admin, a worker subject's connection, which takes the assignment's
fields in place of a kind and content
([a source assigned to a worker subject](#a-source-assigned-to-a-worker-subject)). For
every kind but `recording`, Select content then takes pasted links or
ids: a `gdrive` folder or a `notion` page or database may be given as a link. A
`recording` source takes Zoom meeting ids instead, a `slack` source its channels'
links or ids, one per line, with the notice to post in them
([a Slack source](#a-slack-source)), and a `github` source its repositories by
`owner/name`, with a checklist of what Check found. With pasted links, Check first shows
what each one resolves to, then checks access. Edit items adds pasted links to a source
or removes its items. The form checks the server's rules for those ids before Check is
offered; Check sends `knowledge.source.add` with `dry_run`, and Add stays off until the
form it would send is the one that passed. A refused check or add shows the server's
error as it came back. A shared credential is typed into a password field, sent with the
request and never shown again; changing the kind or the account clears it, so it only
goes to the store it was typed for.

A `gdrive` source's **File types to pull** field holds the `include` it sends as file
patterns separated by commas, semicolons or spaces, `*.gdoc, *.gslides, *.pdf, *.pptx` by
default. A pattern may be written `*.pdf`, `.pdf` or `pdf`, in any case, and the
`include` keys `docs`, `slides` and `sheets` name Google's own types too. Those files have
no extension, so they take the extensions the Drive desktop client shows for them:

| Pattern                                                  | `include`                    |
| -------------------------------------------------------- | ---------------------------- |
| `*.gdoc`                                                 | `docs` (Google Docs)         |
| `*.gslides`                                              | `slides` (Google Slides)     |
| `*.gsheet`                                               | `sheets` (Google Sheets)     |
| `*.pdf`, `*.pptx`, `*.docx`, `*.xlsx`, `*.txt`, `*.csv`  | the extension, such as `pdf` |
| `*.md`, `*.markdown`                                     | `md`                         |
| `*.html`, `*.htm`                                        | `html`                       |
| `*.mp3`, `*.m4a`, `*.wav` and the other audio extensions | `audio` (every audio type)   |
| `*.mp4`, `*.mov`, `*.m4v`, `*.webm`                      | `video` (every video type)   |

A pattern names the type Drive gives a file, not the file's name: `*.md` reads what
Drive types as Markdown, and a `.md` upload Drive types `text/x-markdown` is skipped, as
the `include` paragraph below says. The list is closed: the server lists Drive by MIME
type, each type has an extractor, and audio and video go to the deployment's transcriber.
The field names any other extension it holds
("Loom can't read .zip files from Drive"), refuses a file name, a path or a wildcard
(`report.pdf`, `**/*.pdf`, `*`) and an empty field, and lists the patterns it takes;
Check and Add stay off until it names only these. Under the field, a chip per type adds
its pattern and hands the focus to the field, and **Use the default file types** puts
the four default patterns back. Once the field names an audio or video pattern, a line
under it says that every file of that kind is pulled, whatever its extension, and
transcribed. The form sends the same `include` keys in the server's order, whatever
order the patterns were typed in. A source's details list its `include` under **File
types**, and a filter item's `kinds`, as these patterns.

A worker source's row menu holds up to six items, by the source's kind and the caller.
The server authorizes each call, and a refusal is shown as it came back:

| Worker source                         | Caller                                                              | Items                                                                                                                                   |
| ------------------------------------- | ------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| A source worker's registration        | Its owner with the writer role, or a namespace admin                | Pause or Resume, Sync now unless the registration is `live`, Retire                                                                     |
| A source assigned to a worker subject | The subject that assigned it                                        | Edit assignment with the admin role, Pause with the writer role or Resume with the admin role, Sync now with the writer role, Retire    |
| A source assigned to a worker subject | Any other writer of the namespace                                   | Sync now                                                                                                                                |
| A source assigned to a worker subject | A platform admin                                                    | Retire                                                                                                                                  |
| A source assigned to a worker subject | Every reader, while the source holds a retirement ([turns](#turns)) | Accept the loss…, which the subject that assigned the source or a platform admin can choose; anyone else sees it listed with the reason |

A namespace admin also gets **Privacy and retention…** before Retire on every worker
source, which opens on a source assigned to a worker subject whose copies live in the
namespace ([retention of a source](#retention-of-a-source)) and, on any other, stays
listed with the reason that retention applies to a source whose copies live in the
namespace.

The owner of a source worker's registration, with the writer role, also gets **Edit
selection**, first in the menu, when the list entry carries `worker.source_id`
([changing a source worker's selection](#changing-a-source-workers-selection)). A
namespace admin who is not the owner does not: the server answers that preview `denied`.
**Edit assignment** is first in the menu of the subject that assigned a source
([a source assigned to a worker subject](#a-source-assigned-to-a-worker-subject)), and
the list stops offering it once a review finds that the server knows no preview.

Anyone else gets no menu, except on an assigned source that holds a retirement, where
every reader gets that one item, and on a `live` registration shared with the team, whose
row adds, before Retire, the items that link and unlink a member's own account
([document sources](dashboard.md#document-sources)). A place that takes no new source
offers the unlinks of such a registration and Retire, and nothing else.
Pause, Resume and a registration's Sync now show only when the list entry carries
`paused`, and a registration's only when the entry carries its `worker` block: a worker
row the server reads as neither kind offers Retire alone. Every reader sees a **Paused**
badge on a paused source ([pausing a source](#pausing-a-source)). Sync now on a paused
worker source stays listed and cannot be chosen, with its reason: "Paused" for a
registration, "Paused by" the subject that assigned it for an assigned source. On any
other paused source Sync now is offered, and its answer reads "Paused: resume it first."
A registration's row shows its owner and a namespace admin how its last turn ended, when
it ended and when a refresh was requested; a `live` registration takes no turn, and its
row says nothing of one while none is recorded. Any other reader sees "Sync state is not
shown for worker sources".

Pause, Resume, Sync now and Retire each ask first, then say what the server answered of
the stored copies, from the answer's `copies`: "Stored copies are kept." (after a pause,
with "They are not served while it is paused."), "Its copies are withheld after … and
deleted on … unless it is resumed and verified." with the answer's two times, "Its stored
copies will be removed." or "Nothing is stored for this source." Retire of an assigned
source that held copies says how many are still being removed, or that they are removed,
from the answer's `documents_pending`. An answer without the word says nothing of the
copies after a pause, a resume or a sync request; Retire then keeps the sentence the
source's access gives. The pause of an assigned source shows the two times of its list
entry before the person confirms. Retire offers no choice for a worker source, whose
copies always go: a registration's are read only by its owner, and an assigned source's
by every reader of the namespace.

On the Documents page, Add a source also chooses the destination. The **Destination** select
lists the place the dialog opened from first, then every collection the person writes or
administers that is not a person's own, in tree order. Under it the dialog says who can
see the pick, read over the grants of that collection and of each collection above it,
as the Documents page's header says it; a namespace reads no grants and says that whoever reads
it reads what it imports. A pick that takes no new source says so and keeps Check off. A
shared credential and the `recording` kind stay listed and are unavailable where the
person does not administer the pick; a pick that takes the chosen one away switches the
account to My connected account and a `recording` kind to `gdrive`, clears the typed
credential and says so. Where the
pick's own grants were read whole and none names the person as writer or admin, the
Account field says that a connected account needs a grant in their own name. Link
parsing, Check and Add go to the pick. A passed check shows the destination with who can
see it, the account and what was found, then the server's rule under "Of the people who
can see" the destination. Changing the pick asks for a new check and clears each
statement given for the earlier pick, which the person gives again for the new one: a
tracker's for every reader of the namespace, a GitHub source's for its private
repositories, and a Slack source's that the members were told. Add reads who can see
the pick once more: with the same people the source is added there; with other people,
or when that read fails or is refused, nothing is added and the dialog says which. Each
of those outcomes also clears the tracker's and the GitHub source's statements, which
name the readers the check listed, and the person gives them again before Add; the Slack
statement stays, as its notice names the destination's title. A source added to another
place than the one in view is reported with the place's title and an **Open** action. A
repository's card keeps its fixed destination. The dialog decides no access: the server
authorizes every call on the place it names, and a collection revoked between Check and
Add answers as a missing one does.

A person's **My files** hold no source, so their header's **Add a source** opens the
dialog with no destination picked. The page reads no source list there; the dialog reads
that place's list once, for whether the deployment adds sources: with self-service
adding off, or on a server that does not serve the op, it says so in place of the form,
and a failed read has **Retry**. Otherwise the Destination shows "Pick a collection" and
Check stays off until one is picked. **New collection**, beside the Destination wherever
the Documents page opens the dialog, opens the collection create dialog, at the top level
unless another parent is picked; under its Inside field it says who will see the
collection: everyone who can see the parent picked, in the header's words, or at the top
level only the members the person adds. Cancel there makes nothing and keeps the pick
and its check. After Create the new collection is the pick, and a title that already
names a collection picks that one with its own audience. A collection made at the top
level is a private destination: the person alone reads the copies until they share it.
One made inside a shared collection, or a team's collection picked from the list, is a
team destination: everyone the dialog names under the pick reads what a shared
credential imports. While the server still refuses the grants or the source list of a
collection the dialog just made, or names no grant on it, the dialog reads them again a
second later, three times in all; Check stays off until both answer, and a read that
still fails shows as failed with **Retry**. Closing the dialog with no source added says that the collection
it made stays on the Documents page, with no source; a failed Add keeps the pick and the form.
A source added from a person's **My files** is always reported with **Open**.

The dashboard words who reads a source's copies from the server's `access_rule`
([who reads a source's copies](#who-reads-a-sources-copies)) and states no rule of its
own. The **Access** section of a source's details shows the place's administrator the
policy, one line per limit and how a token that is no person reads where the provider's
permissions decide; **Overview** shows every reader whether Loom keeps a copy and imports
later matches, each only when the answer carries it, and the verified owner of a connected
source that is served also reads there that their own searches get live results from the
provider. The source list's **Who reads** column gives the policy in a few words. In Add a source, the Account choice says that everyone who can see the place
reads a shared credential's copies, and that a connected account's rule depends on the
provider and the account. Check's answer states the rule, shown under the check's
result, and Add also stays off until that answer carries a policy the dashboard words
(`collection_wide`, `source_permission_checked`, `owner_only`, `current_team_access` or
`unavailable`): with no `access_rule`, `not_stated` or a policy it does not know, the
dialog says the server did not say who can read the copies and asks to check again. A
code the dashboard does not
know never reads as one it knows. A source worker's registration shows how it reads
beside its kind on the source's row: read live, a snapshot, or refreshed on its
interval, and that a copy is stored when the rule says one is kept. Its details word the
policy or the reason nobody reads it, whether a copy is kept, and that only the
selected resources are read.

| Operation                                                                                         | Role   | Does                                                                                                                                                          |
| ------------------------------------------------------------------------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`knowledge.source.list`](../reference/operations/knowledge.md#knowledgesourcelist)               | viewer | The namespace's sources, each with its items and last sync request.                                                                                           |
| [`knowledge.source.parse_links`](../reference/operations/knowledge.md#knowledgesourceparse_links) | viewer | Read pasted links as items, each with the kind that reads it or why it is unreadable; no store request, nothing written.                                      |
| [`knowledge.source.inspect`](../reference/operations/knowledge.md#knowledgesourceinspect)         | viewer | One source, its last sync request and the 200 documents the sync worker most recently wrote for it, less those a read leaves out for the caller.              |
| [`knowledge.source.add`](../reference/operations/knowledge.md#knowledgesourceadd)                 | writer | Probe the credential or the caller's connection, then store the source; `dry_run` only probes.                                                                |
| [`knowledge.source.update`](../reference/operations/knowledge.md#knowledgesourceupdate)           | writer | Probe the items it adds with the source's credential or its owner's connection, then store the source with its items added and removed and its new `include`. |
| [`knowledge.source.check`](../reference/operations/knowledge.md#knowledgesourcecheck)             | writer | Probe a stored source with its own credential or its owner's connection now; writes only a source's release from a turned-off API, with its audit row.        |
| [`knowledge.source.rotate`](../reference/operations/knowledge.md#knowledgesourcerotate)           | admin  | Probe a new credential, then replace the stored one.                                                                                                          |
| [`knowledge.source.remove`](../reference/operations/knowledge.md#knowledgesourceremove)           | writer | Retire a source (`confirm` equals the name); `delete_documents` removes its documents for good ([below](#document-sources)).                                  |
| [`knowledge.source.sync_now`](../reference/operations/knowledge.md#knowledgesourcesync_now)       | writer | Record a request for a sync of this source (`full`: list every document; `accept_absent`: accept a held retirement); answers `starts_after`.                  |
| [`knowledge.source.exclude`](../reference/operations/knowledge.md#knowledgesourceexclude)         | writer | Put documents on the source's exclusion list, or take them off it; a listed document's copy is retired ([below](#excluding-documents-from-a-source)).         |
| [`knowledge.source.set_rules`](../reference/operations/knowledge.md#knowledgesourceset_rules)     | admin  | Add, preview, remove or cancel the source's exclusion rules; a rule deletes the stored items it matches for good ([below](#exclusion-rules)).                 |

From a terminal, `loom knowledge source check --namespace <ns> --name <source>` runs the
probe of `knowledge.source.check` and exits 0 only when the source was reached.

A source reads its items, of mixed types, each an object with a `type`: at most 300
(`MAX_ITEMS`) for `gdrive`, and 20 for `linear` projects and `notion`, whose turns read
every item on every pass with no pass-time bound on the listing; a `linear` source reads
up to 100 teams or the one workspace instead, and a `notion` source its one workspace with
up to 100 exclusions. A `gdrive` turn stops at the pass deadline between walk levels and
between items and lists only what changed, but walks its recursive folders and reads each
`file` item's metadata on every pass, one request each, so a source of many single files
costs more per pass than one folder holding them.

| Kind     | `type`                | Fields                                                                                              | Reads                                                                                                           |
| -------- | --------------------- | --------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `gdrive` | `folder`              | `id`, `recursive` (default `false`)                                                                 | the folder's files; with `recursive`, every subfolder's too, to a depth of 8 and 500 subfolders per source      |
| `gdrive` | `file`                | `id`                                                                                                | one file of a kind `include` names                                                                              |
| `gdrive` | `shared_drive`        | `id`                                                                                                | every file of a shared drive                                                                                    |
| `gdrive` | `filter`              | any of `name_contains`, `kinds` (as `include`), `modified_after` (`YYYY-MM-DD`), `in` (a folder id) | the files that match every field it names; the store matches `name_contains` at the start of a word in the name |
| `notion` | `page`, `database`    | `id`, 32 hex digits with or without dashes (stored dashed, lower case)                              | the page and its child pages; the database's pages                                                              |
| `notion` | `workspace`           | none                                                                                                | every page and data-source row shared with the integration ([workspace](#a-page-stores-workspace))              |
| `notion` | `exclude_data_source` | `id`, a data source's id or a link to it (stored dashed, lower case)                                | beside a `workspace` item: none of the data source's rows                                                       |
| `notion` | `exclude_creator`     | `id`, a person's or an integration's id                                                             | beside a `workspace` item: no page, database or data source they created, nor any page under one                |
| `linear` | `project`             | `id` (a project UUID) or `slug_id` (the 12 hex characters a project link ends with)                 | the project's documents                                                                                         |
| `linear` | `team`                | `id` (a team UUID) or `key` (`ENG`), optionally `include`                                           | the team's issues and the data sets `include` names                                                             |
| `linear` | `workspace`           | optionally `include`                                                                                | every team the key sees                                                                                         |

A recursive walk cut at either bound notes `more subfolders than a walk reads`, and its
full turns then retire only a file the store reports deleted or trashed, or one of a
kind `include` no longer names, never one the listing merely lacks. A filter without
`in` searches the files shared with the service account itself, not the shared drives it
is a member of; to read one of those, name a folder of it in `in` or add the drive as a
`shared_drive` item.

`include` (any of `docs`, `slides`, `pdf`, `pptx`, `docx`, `sheets`, `xlsx`, `md`, `txt`,
`csv`, `html`, `audio`, `video`; `docs`, `slides`, `pdf` and `pptx` by default) is the file
kinds a `gdrive` source reads, and a filter's `kinds` narrows it. `md` is a file the store
types `text/markdown`; one uploaded as `text/x-markdown` or as generic binary is not listed.
`audio` and `video` name every file the store types `audio/…` or `video/…`, which is
transcribed ([below](#transcribed-audio-and-video)). During
a rolling upgrade, an `add` or `update` that names `sheets`, `xlsx`, `md`, `txt`, `csv` or
`html` in `include` or in a filter's `kinds` answers 503 `OVERLOADED`
(`reason: "rollout_incomplete"`, `retry_after_s` 30) and writes nothing until every Loom
process runs the build that reads them
([rolling upgrades](../architecture/rolling-upgrades.md), rule 526); `audio` and `video` wait
the same way for the build that transcribes a source's media. Every id keeps
its store's alphabet, and a filter never takes a query string: each field has its own
pattern, and the server builds the store's query from them with every value quoted, so
a filter cannot widen a listing past what its fields say. An item of the same type and
id as another counts once. `add` takes `items`, `links`, or `config` in the form that
names ids per kind, which it turns into items: `gdrive` `folder_ids` (1 to 20) with
`include`, `linear` `project_ids` (1 to 20), `notion` `page_ids` and `database_ids` (1 to
20 in all). A `recording` source takes only `config`: `provider` `zoom` and `ids` (1 to
20 numeric meeting ids); it has no items. `list` and `inspect` answer `items`, `include`, and `config` in that form while
the items fit in it (only non-recursive folders, at most 20 of anything), else `{}`.

A link is read by its form alone, with no request to any store
(`server/knowledge/domain/source_links.py`):

| Link                                                                                                                                     | Item                                                              |
| ---------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| `https://drive.google.com/drive/folders/<id>`, with or without `u/<n>/` or `mobile/`                                                     | `gdrive` `folder`                                                 |
| `https://drive.google.com/file/d/<id>/…`                                                                                                 | `gdrive` `file`                                                   |
| `https://docs.google.com/document/d/<id>/…`, `…/presentation/d/<id>/…`                                                                   | `gdrive` `file`                                                   |
| `https://www.notion.so/<slug>-<32 hex>`, `https://www.notion.so/<workspace>/<32 hex>`, `https://<workspace>.notion.site/<slug>-<32 hex>` | `notion` `page` (`database` with `?v=`, unless `p=` names a page) |
| `https://linear.app/<workspace>/project/<slug>-<id>`                                                                                     | `linear` `project`                                                |

Each link is at most 2048 characters; a longer one is refused as a request-validation
error. A link of another host, with no id, or to something the sync does not read (a
spreadsheet, a single issue) is `unreadable`, with the reason, and so is an `open?id=`
link, which names a folder or a file alike. `parse_links` answers each link of a list in
order; `add` and `update` refuse a call with any unreadable link, or a link of another
kind than the source's, naming the first 10 and counting the rest (`BAD_LINK`). A
project link carries the project's short id, which `add` and `update` resolve to its
UUID with the credential. A folder link names a folder, read without its subfolders,
even when it is a shared drive's root; a recursive folder that is a drive's root comes
back from the probe as a `shared_drive` item, which reads the same files, when the probe
checks it (one of the 20 given last).

The store's API hosts are fixed in the server, so a registered source cannot point the
server at another host. The credential is sealed at rest under its own purpose
(`loom secrets reseal` covers it), held in memory only for a probe, never returned by
any op and never written to an audit row. `add` records the namespace, name, kind,
items, `include`, config, `mine_decisions` and `dry_run`; `update` the namespace, name,
the items added and removed, the new `include` and `mine_decisions`; `rotate` the
namespace and name; `sync_now` its input (namespace, name and `full`); `remove` the
namespace, name and `delete_documents`, and with it the reason, the requester (a principal
lower-cased, an email address only as its person hash, salted by the org as an erasure's
row holds a person), the documents left and on hold, and the change that records the
removal.
`check` is admin-only because its probe spends the source's rate limit.

A probe checks a sample of the items: every item while there are at most 20, otherwise
the 20 given or added last, and answers `checked` and `sampled: true`; `update` probes
the items it adds and, when it changes `include`, the file items the source keeps (the
same sample of them, so a kept file outside it of a kind the new `include` drops is not
refused: the next turn notes it, and the next full listing retires its document). A
probe of a recursive folder counts its own files only and answers `more: true`. A file
item outside the sample that the store refuses is reported by the next sync turn as
`item <n>: http_404` (`<n>` counts from 0, in the order `list` answers `items`), and the
turn goes on with the rest; its document is retired by the next full listing. A shared
drive outside the sample that the account lost is noted the same way, with
`listing: an item listed nothing` ("Incomplete" on the dashboard), and a lost folder
lists nothing. Either fails every full listing (`failed`, naming the item), which keeps
the stamp, retires nothing and leaves the full request waiting, so every pass lists in
full until the item is shared again or removed. A `gdrive` probe exchanges the key for a
read-only token, checks every sampled item together (one call each: a folder, a shared
drive, a file, a filter's `in` folder) and reads the first listing page, 1000 files at
most, of the folders, of each shared drive and of each filter. A `linear` probe reads
the first page (50 documents) of every project together, so a project the key's account
cannot see refuses the probe. A `notion` probe reads each listed page and database in
turn (one in the trash refuses) and counts the listed pages and the first 100 pages of
each of up to three databases (read from each database's first data source), so a probe
of 20 ids stays well inside its bound at the store's pace; `more` says the count leaves
pages out. A `recording` probe exchanges its credential, reads each id and counts the
recordings it lists. Each is bounded as a whole by
`LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S` (default 20 s); past it `add`, `update` and
`rotate` answer `SOURCE_UNREACHABLE` and `check` answers `reachable: false`.

Every write of a namespace's sources (`add`, `update`, `rotate`, `remove`, `sync_now`,
and the retirement when the namespace goes: `code.repo.remove`, `namespace.delete`,
`collection.delete` and the erasure step `knowledge_sources.retire`) is serialized by a
lease, so a write's checks still hold when it writes; a probe runs outside it. A write
that finds the lease held past a short wait answers `OVERLOADED` and can be retried; one
whose lease store cannot answer is refused, never run unlocked. `loom secrets reseal`
takes the lease too: it reads each row again under it, leaves one that was erased since
its scan, so it never brings back an erased row, and writes the rest at that row's
version + 1.

Under the Postgres authority a namespace's sources, their push setup and its mirrors are
Postgres rows, one row a name, which the first boot copies from ClickHouse once
([storage layout](../architecture/storage-layout.md#the-postgres-tables)). A write
rewrites its row in place, and an `add` that finds the name held by another active
source answers `SOURCE_EXISTS` from the write itself, whatever the checks before it read.
The namespace erasure retires the Postgres rows first
(`pg_knowledge_sources.retire`), then `knowledge_sources.retire` retires the rows the copy
left in ClickHouse. `loom secrets reseal` writes a Postgres row only while it still holds
the value read, and reseals the rows left in ClickHouse as above. An owner's deletion and
a restore's cleanup list the owner's rows in both stores, so a row the copy left in
ClickHouse alone, such as an older binding of a name, is deleted with the rest.

A removed source's row stays, inactive and with its credential cleared.
`delete_documents` removes every copy of the source's documents for good: none can be
restored. Before the retired row, the call writes a change of the source (cause
`source_removed`) that records its `reason` (`privacy`, the default, `legal`, `quality`
or `other`), its `requester` (an email address or a principal, the caller by default) and
the copies it found. It removes copies for up to 20 seconds, then answers
`documents_pending`, the copies left, `documents_on_hold` and `change_id`. A mirrored
source's copies are removed from the namespace's mirror, and its count is withheld
(`documents_withheld`). The namespace's admins are emailed which source lost how many
documents and why, never a title, an address or who asked. The row also carries the
request for the sync worker, even when no document is counted yet (a sync turn running at
that moment may still write one); the worker removes what is left the same way and clears
the request once none is left. A request whose change cannot be read waits: the worker
never retires those documents restorably instead. The call waits for every live server to
run the release that records the removal (`OVERLOADED`, reason `rollout_incomplete`), and
MCP refuses `delete_documents`. A worker source's owner, with the writer role, or the
namespace's administrator removes it the same way; it keeps its stored registration, and
its copies are queued for retirement either way, uncounted, as for any mirrored source,
restorably without `delete_documents`. A source assigned to a worker subject is removed only by the
subject that assigned it or a platform admin, and its answer counts the copies still to
retire ([removing an assigned source](#removing-an-assigned-source)). Removing a repository
(`code.repo.remove`) retires the sources registered on its namespace the same way and names them in `sources_deactivated`; the
purge of the repository's code index that follows deletes their sync state (it lives in
`loom.code_index_state`) and the namespace's documents, and leaves the inactive source
rows. An `add` that probed while the repository was being removed answers
`NAMESPACE_INACTIVE`, or, when it lands before the namespace is deleted, is retired with
it.

A source ends with its namespace: `namespace.delete`, `collection.delete` and a
namespace erasure (`knowledge_sources.retire`, before any step that deletes a document;
[step order](../architecture/storage-authority.md#erasure)) retire its sources the
same way, under the same lease, so no source keeps a credential for a namespace that is
gone. A deleted namespace's source documents stay, as a `remove` without
`delete_documents` leaves them; `knowledge.source.remove` with `delete_documents=true`
still accepts the retired source and removes them for good. An `add` or `update` while an erasure
that will still run covers the namespace answers `ERASURE_RUNNING` (409, retryable)
until it finishes, since the erasure may have read the sources already. The erasure step
then waits for each source's sync turn still running, so no turn writes back a document
or a mined decision after the later steps erase them.

`namespace.restore` brings the namespace back, not its sources: their credentials were
cleared, and the restored documents keep the retired source's name, so an admin removes
it with `delete_documents=true`, waits for the sync worker to remove its documents for
good (`add` answers `SOURCE_DELETE_PENDING` until then), and adds it again; its next sync
writes the documents back.

A person's own collection, `personal-` namespace or single sign-on `u-` namespace holds
no source (`PERSONAL_NAMESPACE`): a user erasure erases what the person wrote, and a
source's documents are the sync worker's. A namespace claimed at sign-up is refused the
same way, a person's or an agent's: its directory row's owner is the namespace itself.
The name forms are refused by form alone, so a shared namespace registered under such a
name is refused too, and so is one registered with its own name as `owner_email`.

A user erasure revokes the person's grants, so each connected source they own stops and
its copies are retired, while a shared-credential source keeps syncing, and in a
collection only that person read its documents stay until the collection is erased: by
`collection.delete` from an admin of it, or by a `namespace` erasure, which an admin of
it or an org admin requests.

The sources of a collection left with no reader keep syncing: Loom retires none of them.
The status of any user erasure in the org (`erasure.status`, and the details of an erasure
on the Erasures tab of the dashboard's Holds and erasures page) names them, as the org stands when it is read
([sources left without a reader](./memory/retention-and-erasure.md#sources-left-without-a-reader)).
An org admin then erases the collection with a `namespace` erasure, or asks a platform
admin to grant it a reader.

A source whose namespace stops being the repository's trunk (a repository retired by
editing the deployment's configuration, or a branch that now outranks the trunk) keeps
syncing into its namespace, and the documents it writes from then on carry no
`repo:<id>` tag. Since that tag comes from the code repository registry, a pass stops
after its retirements (`RegistryUnread`) while the self-service registry has never been
read, for every source, and the next pass tries again.

A source's documents are the live documents of its namespace that carry the tag
`source:<name>` and that the sync worker wrote (actor `worker:knowledge-source-sync`).
No token maps to that actor, so a document a caller tags `source:<name>` is never a
source's: it is not counted, listed or retired, and it never holds a name. The
`source:*` tags of a document the worker wrote belong to the worker: a tag edit
(`knowledge.update_metadata`) or a re-save of the same text (`knowledge.add`, `upsert`,
`bulk_add`) by anyone else, which keeps the worker as the document's author, may change
its other tags but not add or drop a `source:*` one (`SOURCE_TAGS_LOCKED`). The
`source_*` keys of its metadata belong to the worker in the same way: such a re-save
sends them as they are stored and may change the other keys, and one that adds, drops or
changes a `source_*` key is refused (`SOURCE_METADATA_LOCKED`). A caller tags its own
documents freely and sets any metadata on them.

A name is free for `add` only while no document of an earlier source of that name is
live, since a new source of the name would take them over. A removed source whose
documents wait to be removed refuses its name with `SOURCE_DELETE_PENDING` until they
are gone; one whose documents were kept refuses it with `SOURCE_DOCUMENTS_KEPT` until
they are removed (`knowledge.source.remove` with `delete_documents=true`, which takes
the removed source and removes them for good). A removed source with no documents frees its name at once.

`update` takes `add_items` and `remove_items`, each also as links (`add_links`,
`remove_links`), and a new `include`. An added item of the same type and id as a stored
one replaces it, so a folder becomes recursive by adding it again with `recursive`; the
answer's `removed` names each item replaced, as it was held. A shared drive added for a
folder of its id, as a `shared_drive` item or as that folder made recursive at the
drive's root when the probe checks it (one of the 20 given last), replaces the folder. A
folder given beside a drive of its id that the source keeps or is given, to `add` or
`update`, adds nothing. It re-reads the source under the lease and writes the change at
the next version; a source another change moved during its probe answers `OVERLOADED`
(retry), and one removed and added again meanwhile answers `SOURCE_REPLACED`. An
`include` restated as it is changes nothing, and so does an added item the source
already holds as it is: such a call, as a retry sends it, answers the source as stored
with `added: []`. A retried call that removed an item answers `BAD_CONFIG` naming it,
since the first one removed it; a folder link names what the source holds at it (a
recursive folder, a shared drive), so only an item given in `add_items` changes how a
held folder is read, and an item given in the same call wins over a link to the same
thing. Removing every item is refused (`BAD_CONFIG`): `remove` ends a source. A folder
link or `remove_items` folder entry removes the shared drive of its id when the source
holds it as a drive. Every update that changes the source asks for a full listing on the
next sync turn, so an added item's files and a newly included kind's come in then, and a
removed item's documents and a dropped kind's are retired, unless a recursive walk is
cut at its bound (see above). `loom knowledge source list`, `add` and `update` call
these ops on a running server as the token's principal, with repeatable `--link` and
`--item-json` (and `--remove-link`, `--remove-item-json` for `update`); `add` reads the
credential from a file (`--credential-file`). The `worker-*` commands call the source
worker setup ops, and `loom knowledge source live --name <source> --resource <id>` reads
one selected resource of a worker source through the caller's linked account and prints
it, storing nothing. The server answers them only to a call that declares session
protection, which a command does when its output is a terminal
([command line](../architecture/mcp-source-worker-boundary.md#command-line)).

On a source worker profile whose operator allows it, a member of the collection connects
their own account in a browser. `knowledge.source.worker_accounts` marks such a profile
`authorization: person` and gives its `connect_url`; every other profile is `operator`,
where an operator provisions the connection the member enrolls. The browser opens the
authorization server's page and returns with one of four results: `connected` (the
account is linked and serves the person's own reads in the collection), `declined` (the
person refused the consent), `expired` (the attempt is older than ten minutes, was
already used, or was started in another browser or by another person; start again) and
`unavailable` (the person's access or the collection's approval changed meanwhile, or
the worker could not finish; start again). Loom passes the code to the worker and never
holds the token
([a person's own authorization](../architecture/mcp-source-worker-boundary.md#a-persons-own-authorization)).

In the dashboard, the Documents page's open Sources section shows **Worker accounts** beside
Add a source wherever the server answers the member's accounts; a deployment with no
source worker shows nothing. The `connect_url` of a profile opens that section, on a
collection that has no source yet too. The dialog lists each approved profile by its
worker and profile ids, with its approved modes, whether team reads are approved, and
whether the member's account is connected. **Connect my account**, on a profile a
person authorizes, opens the authorization server's page; "Connecting is not available
here" means the server refused the start. A profile an operator provisions takes the
connection's ID and generation the operator gives, unless its worker enrolls no account,
where the row says to ask the operator, and **Enroll connection** enrolls it, as
`loom knowledge source worker-enroll` does. From a profile a person authorizes, the browser returns to the
collection on the Documents page, whose Sources section says once how the attempt ended: "Your account is
connected.", "You declined; nothing was connected." or "The account could not be
connected." A collection that has no source yet shows the section for that sentence,
also where it offers no **Worker accounts**. An expired attempt stays on the return page,
which says to connect again.
**Disconnect** asks first and then says what became of the credential, as below; after
`pending` the row offers **Try again**.

A collection administrator sees **Worker profiles** beside **Worker accounts**. Its
dialog lists every profile the operator provisions for the organization by its worker
and profile ids, with the modes and team reads the operator allows and whether the
collection approves it. The administrator ticks the modes, and team reads where the
operator allows them, and presses **Save approval**; **Revoke approval** removes an
approval, also one of a profile the operator no longer provisions. Each asks first,
naming the worker and the profile. An approval that leaves live reads out says that no
source can be added on the profile until the approval includes them, and a first
approval on a worker that enrolls no accounts says that no account can be connected
until its operator configures enrollment. An approval that includes a mode that keeps
copies, or team reads beside live reads, says that they are served only where the
operator has turned them on (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPIES_ENABLED` for copies,
`LOOM_KNOWLEDGE_SOURCE_WORKER_TEAM_READS_ENABLED` for team reads). A change of an
approval and a revoke say what the write does: every source already registered on the
profile in the collection ends, its live reads are refused, and a source that keeps
copies is retired and its copies are queued for removal. A revoke also says that
accounts already connected stay connected at the worker until each person disconnects
theirs. When the approval changed after the dialog read it, the dialog says so and shows
the approval as it is
([collection approvals](../architecture/mcp-source-worker-boundary.md#collection-approvals)).

From a terminal, `loom knowledge source worker-connect --namespace <ns>` prints one line
for each profile a person authorizes: the worker id, the profile digest, `connected` or
`not connected`, and the address to open in a browser. It starts no connection: the
browser that starts one must finish it.

A member disconnects their own account on a profile with
`knowledge.source.worker_disconnect`, or `loom knowledge source worker-disconnect
--namespace <ns> --worker-id <id> --profile-digest <digest>`. Loom stops reading through
the account at once, then asks the worker to delete the stored token, and answers what
became of the credential: `deleted`; `kept`, for a credential an operator wrote, which
the operator removes; `pending`, when the worker has not confirmed the deletion yet, so
run it again; or `none`, when you have no account there. Sources that read through the
account stop. Their stored copies are kept, stop being served at once, and are removed
when the source is retired, so a disconnect deletes no document. Connecting again
creates a new connection
([worker account stores](../architecture/mcp-source-worker-boundary.md#worker-account-stores)).

| Code                     | When                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `NAMESPACE_INACTIVE`     | `add`, `update`, `rotate` or `sync_now` names a namespace whose directory row is inactive, a collection the tree no longer holds, or a namespace deleted while the probe ran.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `PERSONAL_NAMESPACE`     | `add`, `update`, `rotate` or `sync_now` names a person's own collection, `personal-` namespace, single sign-on `u-` namespace or a namespace claimed at sign-up, which holds no document source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `ERASURE_RUNNING`        | `add` or `update` names a namespace an erasure that will still run may cover (409, retryable); retry once the erasure finishes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `BAD_NAME`               | The name is not 2-32 lower-case letters, digits, `-` or `_`, starting with a letter.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `BAD_KIND`               | The kind is not one the server serves, or `update` names a `recording` source, which has no items, and names an item, a link or `include`, or no switch (`mine_decisions`, `recording_links` or `kind_options`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `BAD_CONFIG`             | The config or an item has an unknown key, a malformed folder, file, drive, project, page, database, space or meeting id or filter field, an unknown `include` value or an unknown `provider`; a `notion` config has no id or more than 20; a source has more items than its kind holds (300 for `gdrive`, 20 for `linear` and `notion`); a `notion` source's items break a [workspace](#a-page-stores-workspace) rule; `add` takes `config` with `items` or `links`, or none of them; `update` names no item, link, `include`, `mine_decisions` or kind option, names `mine_decisions: true` for a source that is never mined, removes an item the source does not hold, adds and removes the same item, or removes every item; a `file` item is of a kind `include` does not name or of a type the sync does not read, or a `filter`'s `kinds` share none with it; `kind_options` are sent to a source that takes none, or name a key its kind does not take or a value its option refuses (reason `kind_options`); or any other field that does not fit the kind or the source. The message names what to fix. |
| `BAD_LINK`               | `add` or `update` was given a link that names no item, or one of another kind than the source's; the message names the first 10, each quoted to 40 characters, and counts the rest.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `SOURCE_EXISTS`          | The namespace has an active source of that name.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `SOURCE_QUOTA`           | The namespace has `LOOM_KNOWLEDGE_SOURCES_MAX_PER_NAMESPACE` active sources (default 8).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `NO_ROOT_SECRET`         | The deployment has no sealing root (`LOOM_SEALING_SECRET` or `LOOM_SEALING_KMS_KEY`), so a credential cannot be stored.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `CREDENTIAL_REFUSED`     | The credential is empty or not of the kind's form, the store refused it, or (`update`) the stored credential no longer opens: rotate it first; nothing is stored.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `SOURCE_UNREACHABLE`     | A folder, file, shared drive, filter `in` folder, project (by id or short id), page, database, space or meeting is not visible to the account or integration, a page, database, file or folder is in the trash or an id is no folder, the store failed or rate-limited the probe, or the probe timed out; nothing is stored.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `CONNECTION_UNAVAILABLE` | A connected account cannot be used for the source: the person has no usable connection of the source's kind, the provider's OAuth client is not configured, permission-checked sources are off (`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED`), the connection was replaced or disconnected, or the source's owner is not named as writer or admin on the namespace or collection itself (a grant held through a group or through a collection above it does not count). The answer does not say which; nothing is stored.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `SOURCE_DELETE_PENDING`  | `add` names a removed source whose documents are still waiting to be removed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `SOURCE_DOCUMENTS_KEPT`  | `add` names a removed source whose kept documents are still live; remove them for good first with `knowledge.source.remove` and `delete_documents=true`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `SOURCE_REPLACED`        | `update`, `rotate`, `sync_now` or `push_confirm`'s source was removed and added again during the call (409); act on the current source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `SOURCE_WORKER_OWNED`    | `check`, `rotate`, `push_configure`, `push_status` or `push_confirm` names a worker-owned source, which these operations do not manage, `update` names one with a change it does not take, where the field's own refusal does not answer first ([what `update` takes of a worker source](#what-update-changes-on-a-worker-source)), `update` with `paused` or `sync_now` names a worker row that is neither a source worker's registration nor assigned to a worker subject, or `add` or `worker_assign` names a removed one that was not assigned to a worker subject (422); a retry is refused the same way.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `SOURCE_PAUSED`          | `sync_now` names a paused source (409); resume it with `update` (`paused: false`), then ask again.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `SOURCE_RETIRING`        | `add` or `worker_assign` names a removed source assigned to a worker subject whose removal is not cleared yet (409); retry later, or use another name.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `OVERLOADED`             | Another write of the namespace's sources held the lease past a short wait; or `add` or `update` would store a source a build without items cannot read while such a build may still serve ([rolling upgrades](../architecture/rolling-upgrades.md), rule 49), or sends `kind_options` while a build that does not keep them may (rule 518, `reason: "rollout_incomplete"`); or an `update` or `rotate` found the source's items, config or credential changed by another write during its probe (503, `retry_after_s`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `SOURCE_ADDRESS_TAKEN`   | `knowledge.source.worker.put` names a document whose address holds a live document the source does not own (409); nothing is written.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `SOURCE_TAGS_LOCKED`     | A write that keeps the sync worker as a document's author changes its `source:*` tags.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `SOURCE_METADATA_LOCKED` | A re-save that keeps the sync worker, or the code pass that writes a repository's Markdown files, as a document's author adds, drops or changes a `source_*` key of its metadata.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `SOURCE_NOT_FOUND`       | No active source of that name in the namespace (404); for `remove` with `delete_documents=true`, no source of that name was ever registered there.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `CONFIRM_REQUIRED`       | `remove`'s `confirm` is not the source's name.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `BACKEND_UNAVAILABLE`    | `remove` could not retract the links and aliases the source's documents own (503, `retry_after_s` 5); the source is not removed, so call it again.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |

A probe's error names the HTTP status (`http_403`), never the store's response text.

### Listing a worker account's resources

Before a worker source is registered, its owner can see what their own account on an
approved profile holds, or search it, and pick the ids the source will read. The listing
imports nothing: Loom asks the source worker for one page of ids and titles and keeps
none of it.

```bash
loom knowledge source worker-resources --namespace handbook \
  --worker-id <worker> --profile-digest <digest> --connection-id <account>
loom knowledge source worker-resources --namespace handbook \
  --worker-id <worker> --profile-digest <digest> --connection-id <account> \
  --query "tide tables"
```

Each line is a resource: its id, a tab and its title.

```text
doc:4f2a	Tide tables
doc:91c0	Lamp room rota
```

Standard error says `more: --cursor <cursor>` when another page follows; give that
cursor with the same `--query` to read it. "This list may not be everything." means the
server offers no further page and may have left rows out. An id is what
`worker-preview --resource <id>` takes. The worker, profile and account ids come from
`loom knowledge source worker-accounts`. A server that does not list its resources
answers `unsupported` without a query, and a profile with no search tool answers it with
one. A caller in a declared session sends the same fields to
`knowledge.source.worker_resources`; who may call it and what it keeps are in
[listing and search](../architecture/mcp-source-worker-boundary.md#listing-and-search).

In the dashboard, **Pick from a list** sits under the resource ids wherever a worker
source's selection is entered: when a source is registered
([registering a worker source](#registering-a-worker-source)) and in **Edit selection**
([changing a source worker's selection](#changing-a-source-workers-selection)). Nothing
is read until it is pressed. It then lists the account's resources, one checkbox each,
with the title and the id under it; a resource without a title is named by its id. A
search is sent on Enter, and emptying the box lists again. A tick adds the id to the
selection and an untick removes it: the ticks and the typed lines are one list, and an
id that no row shows stays in it. **Show more** reads the next page. "This list may not
be everything." under the rows means what it means on the command line: the server
offers no further page and may have left resources out, so an id the list does not show
can still be typed. At 240 ids, the most a source reads, an unticked row cannot be
ticked. A server that does not list its resources reads "This server does not list its
resources. Search for them, or type the ids.", and one that cannot be searched "This
server cannot be searched. Clear the box to see its list, or type the ids." Any other
answer than `ok` shows one sentence and no row, with **Try again** after `overloaded` or
`timeout`; a busy worker on a later page keeps the rows already read. A server that does
not serve the operation shows no **Pick from a list**. The ids and titles stay in the
dialog: the dashboard writes them to neither browser store nor the address.

### Registering a worker source

A writer of the collection registers a worker source on their own connected account,
from the dashboard or the command line. Both preview first: the preview checks through
the account that it reads every selected resource, writes nothing, and says who will
read the source and whether Loom keeps a copy. A registration sends that preview's
proof, so nothing is registered that was not previewed.

On the dashboard, the row of a connected account in the **Worker accounts** dialog
offers **Add a source** wherever the Sources section offers it. The account is the
row's, so the dialog asks for:

- a name: 2 to 32 lower-case letters, digits, `-` or `_`, starting with a letter;
- a mode, among those the collection approves on the profile, with **Live** first:
  **Live** reads a resource when someone asks and keeps no copy, **Snapshot** keeps a
  copy of each resource, read once, and **Scheduled refresh** keeps a copy of each
  resource and reads it again on a schedule. A profile with one approved mode shows that
  mode and no choice;
- for a scheduled refresh, **Refresh every**, 5 to 1,440 minutes;
- for a live source on a profile that approves team reads, **Other members can read it
  through their own accounts**;
- the resource ids, one a line or picked from the account's list
  ([listing a worker account's resources](#listing-a-worker-accounts-resources)), 1 to
  240 of them.

**Preview** shows who reads through the source ("Only you, through your own account." or
"Members of the collection, each through their own linked account."), whether Loom
stores a copy of each resource, the server's sentence on what the mode reads and keeps,
how many resources are selected and the time the preview holds until. **Add source**
registers the previewed source, and the Sources list is read again. It stays off for a
preview that does not say who reads the source or whether a copy is kept, or that says
either in a word the dashboard has no sentence for. A change to any field discards the
preview, and so does its expiry or a `stale` answer: "The preview no longer holds:
preview again." `name_taken` reads "A source already has this name: choose another."
`overloaded` is repeated by the person, never by the dialog: it reads "The source worker
is busy: try again." at the preview and "Loom was busy and changed nothing: try again."
at the registration, which keeps the preview. When the registration's answer is lost,
the dialog says the source may have been added and the Sources list is read again, which
shows whether it was. A deployment that keeps no worker copies answers `unavailable` for
the two copying modes. A server that does not serve the preview closes the dialog and
offers **Add a source** no more.

From a terminal, the preview and the registration are two commands that take the same
fields ([command line](../architecture/mcp-source-worker-boundary.md#command-line)):

```bash
loom knowledge source worker-preview --namespace handbook --name wiki \
  --worker-id <worker> --profile-digest <digest> --connection-id <account> \
  --mode live --resource doc:4f2a --resource doc:91c0 --save preview.json
loom knowledge source worker-register --namespace handbook --name wiki \
  --worker-id <worker> --profile-digest <digest> --connection-id <account> \
  --mode live --resource doc:4f2a --resource doc:91c0 --preview-file preview.json
```

### Seeing what a worker account's server supports

Anyone who reads the collection can ask what the server behind their own account
supports before a source is registered: whether it lists its resources, whether the
profile searches it, and whether it reports revisions or changes. Loom asks the source
worker, which asks the server, and stores nothing.

```bash
loom knowledge source worker-capabilities --namespace handbook \
  --worker-id <worker> --profile-digest <digest> --connection-id <account>
```

Each line is a key and its word:

```text
listing: supported
search: unsupported
revisions: unsupported
removal_evidence: unsupported
subscriptions: supported
list_changes: unsupported
complete_enumeration: unknown
document_permissions: unsupported
```

A word is `supported`, `unsupported` or `unknown`. Three keys are never `supported`,
whatever the server: `removal_evidence` and `document_permissions` are always
`unsupported`, since no server proves that a resource is gone or says who may see a
document, and `complete_enumeration` reads `unknown` for a server that lists its
resources, which may still leave some out. A caller in a declared session sends the same
fields to `knowledge.source.worker_capabilities`; the rule for each word is in
[what a server supports](../architecture/mcp-source-worker-boundary.md#what-a-server-supports).

In the dashboard, **What this server supports** opens the same answer in two places: on
a connected account in the **Worker accounts** dialog, which is where to read it before
choosing how a source is read, and in the row menu of a source worker's registration,
for its owner alone. A source assigned to a worker subject has no such item. The panel
lists the eight keys, each with one sentence and one of three words: **Yes** for
`supported`, **No** for `unsupported` and **Not known** for `unknown`, and for any word
the dashboard does not know. It asks each time it opens and keeps no answer. An answer
other than `ok` shows one sentence and no key: "Not available for this account" for
`denied`, "This server's answer could not be read." for `unsupported`, and the worker's
status for the rest, with **Try again** after `overloaded`, `timeout` or a failed
request. A server that does not serve the operation reads "This server does not report
what it supports." The panel only reports: it hides no mode and no control.

### Changing a source worker's selection

The owner of a source worker's registration changes which resources it holds and keeps
the source: its id, its name and the stored copies of the resources that stay. Only the
selection changes. Another worker, profile, account, mode, interval or team access is a
removal and a new registration.

The owner reads the source's id from `loom knowledge source list` (`worker.source_id`,
answered to the owner alone), then previews and registers the new selection with it:

```bash
loom knowledge source worker-preview --namespace handbook --name wiki \
  --worker-id <worker> --profile-digest <digest> --connection-id <account> \
  --mode snapshot --selection-file selection.json --replaces <source id> \
  --save preview.json
loom knowledge source worker-register --namespace handbook --name wiki \
  --worker-id <worker> --profile-digest <digest> --connection-id <account> \
  --mode snapshot --selection-file selection.json --replaces <source id> \
  --preview-file preview.json
```

The preview saves its answer to the new file `--save` names and prints a summary; the
registration prints its answer as JSON on standard output. Each adds one or two sentences
on standard error. The preview checks the new selection through the owner's account,
writes nothing on the server and says what the change does:

```text
Adds 2, removes 1, keeps 3; 1 stored copies will be removed.
Members who linked this source must link it again.
```

The second line is printed for a source shared with the team: a member's link is made
for one selection, so each member links again (`loom knowledge source worker-link`, or
**Read with my account…** in the source's row menu on the dashboard). The
registration prints what becomes of the stored copies: "1 stored copies will be
removed; the rest are kept.", "Stored copies are kept." or "Nothing is stored for this
source." The source's next sync turn removes the copies of the resources taken out and
reads the added ones; a kept resource's copy is not read again. A paused source stays
paused, and its removed copies go on the first turn after it is resumed.

A refused replacement says why. `denied` adds "Only the selection changes: the worker,
profile, connection, mode, interval and team access must be the source's own."; it is
also what a source the caller does not own answers. `stale` means the source changed
since the preview (it was paused, resumed or replaced again), so preview again.
`name_taken` adds "The server that answered does not replace selections yet. Try
again." Both commands declare session protection at a terminal, so the preview's answer
is saved with `--save` and never through a redirect, which does not declare and is
answered `denied`. A caller in a declared session sends the same fields to
`knowledge.source.worker_preview` and `knowledge.source.worker_register`. The operations
and their checks are in
[replacing a selection](../architecture/mcp-source-worker-boundary.md#replacing-a-selection).

On the dashboard, the owner opens **Edit selection** in the source's row menu
([document sources](#document-sources)). The dialog reads the source, says how it reads
and whether Loom keeps a copy, and lists the selected resource ids one a line, in their
stored order. **Pick from a list** under them shows the account's resources with a
checkbox each, and a tick or an untick changes the same list
([listing a worker account's resources](#listing-a-worker-accounts-resources)). Only the
list is edited: the worker, profile, account, mode, interval and
team access go back as the server answered them. **Preview** cannot be used while the
list is empty, repeats an id, holds more than 240 ids or equals the stored selection.
The preview can take a few minutes for a large selection, and **Cancel** stops it. Its
answer is shown before anything is saved:

- "Adds 2, removes 1, keeps 3.";
- how many stored copies will be removed, or "No stored copy is removed.";
- what the source's mode reads and keeps;
- for a source shared with the team, "Members who linked this source must link it again."

**Save** registers the previewed selection with that preview's proof and says what
becomes of the stored copies. A change to the list discards the preview, and so does its
expiry or a `stale` answer: "The source changed, or the preview expired: preview again."
A `denied` answer adds "Only the selection changes here: to change the mode, interval,
connection or team access, retire the source and register it again.", and `name_taken`
reads "This server is being upgraded: try again." The ids stay in the dialog: the
dashboard writes them to neither browser store nor the address.

### A source assigned to a worker subject

An agent that runs beside an account host reads its documents through the host's own
tool channel, which holds the credential. A namespace administrator assigns such a
source to the agent's worker subject with `knowledge.source.worker_assign`
(experimental; `loom knowledge source assign`). A team's shared index is assigned the
same way to a service account that runs the worker
([a team's shared namespace](#a-service-accounts-source-in-a-shared-namespace)). The
assignment names who syncs (`worker_subject`: an agent's subject `sa:<trust>:<agent>`,
or a service account's), the reader that subject
runs, the host's id of the connection (`ref`) and its `generation`, the digest of the
approved reader profile, and what to read: 1 to 1,000 document ids with
`selection: selected`, or one container id with `selection: listed`. Its own fields take
no address, tool name or credential. An item id is the host's opaque id and is shown to
every reader of the namespace, so never put a secret in one. The assignment writes no
document and starts no sync.

Binding a source to a profile is a person's act: over MCP, an assignment whose
`profile_digest` is not the one the source is already assigned, a new source's included,
is refused with `OP_NOT_ON_MCP` naming `profile_digest`. The digest is compared again
under the source's lease, so the call is refused too when a person rebinds or removes the
source while it waits. HTTP, an SDK and the CLI serve it, and the dashboard creates an
assignment: **Add a source**, with **Account** set to **A worker subject's connection**.
An agent may still change an assignment's other fields by sending the digest it holds.
Approving a worker profile (`knowledge.source.worker_approve`) is not on MCP at all.

```bash
loom knowledge source assign --namespace fleet-scout --name notes \
  --worker-subject sa:fleet:scout --reader pages --ref notes-1 --generation 1 \
  --profile-digest <64 hex digits> --selection selected --item page-1 --item page-2
```

The answer is `{name, source_id, created, changed}`. The same call again writes nothing
and answers `changed: false`, so a host can apply its wanted state as often as it
likes; a changed `generation`, `profile_digest`, `selection`, item list,
`max_documents` (2,000 by default, at most `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` and
never above 200,000) or `paused` writes one version of the same source.

`--dry-run` previews the assignment and writes nothing
(`knowledge.source.worker_assign_preview`, experimental, with the same input):

```bash
loom knowledge source assign --dry-run --namespace fleet-scout --name notes \
  --worker-subject sa:fleet:scout --reader pages --ref notes-1 --generation 1 \
  --profile-digest <64 hex digits> --selection selected --item page-1 --item page-2
```

```text
Would create source notes.
Read by: every reader of the namespace.
A copy is stored.
Later matches are not included: only the items named are read.
Items named: 2.
Nothing was written.
```

The preview makes every check the assignment makes and answers the same refusal.
Otherwise it answers `created` and `changed` as the assignment would, the `access_rule`
the source would then show, `stores_copy`, `includes_later_matches` and `item_count`,
and `spec`: what the profile's spec is proven to do, from the newest qualification
report of that digest on a source of this namespace (its API version, its transport, its
data sets with their declared words and their capability ceiling, and when it ran),
null when no source here holds one. Its ceiling is judged for the source as the
assignment would store it, its access included. `knowledge.source.worker_profiles`
answers a `spec` for each profile from the same report, its ceiling judged for the
source that stored it. When the reports cannot be read, the preview fails, and
`knowledge.source.worker_profiles` still lists every profile, each with a null `spec`,
and the answer's `degraded` names `spec_unread`, so a failed read never hides an
approval to revoke. The preview holds nothing between the two calls, so the assignment
checks again. Against a server that does not know the operation the command prints
"This server cannot preview; nothing was written." and exits 2.

- An agent's source lives only in that agent's own namespace, and a source of any
  other worker subject only in a shared namespace; every reader of the namespace reads
  its copies (`access_rule` answers `collection_wide`). Any other pairing answers
  `SOURCE_WORKER_NAMESPACE` (422).
- With `access: mirrored` (`--access mirrored`) each upload carries the access list the
  worker read upstream, and a copy is read only by the namespace's readers its list
  admits, while the list is younger than `permission_lag_bound_s`
  (`--permission-lag-bound-s`; by default `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`, at
  least twice the sync interval and at most the cap
  `LOOM_KNOWLEDGE_SOURCE_PERMISSION_LAG_MAX_SECONDS`, 6 hours unless it is raised):
  `access_rule` answers `source_permission_checked`. A group admits nobody
  (`groups_not_expanded`) unless the source's [identity stream](#identity-turns) is on,
  which stores its groups' members. The preview answers the deployment's limits on the
  bound, and a bound above the cap answers `BAD_CONFIG` (422) with reason
  `bound_above_cap`, naming the setting and its value. Inspect answers the bound reads
  apply as `access_rule.permission_lag_bound_s`, and `capped: true` while the source's
  own is above the cap: reads apply the cap until it is raised. At runtime a platform
  admin changes the cap, and the governance journal records each change. `changed_since`
  on a mirrored source answers `BAD_CONFIG` (422): it lists every document each turn.
  Until every process runs the build that stores lists, `access: mirrored` answers
  `OVERLOADED` (503, `rollout_incomplete`)
  ([access lists on worker uploads](../architecture/access-lists.md)).
  The source worker reads a list through its mapping's access paths and sends it only on
  a mirrored turn of a server that stores lists; a document that carries a list is not
  uploaded to any other server, and the turn counts it `withheld_n1`
  ([the engine's access lists](../architecture/source-mapping.md#access-lists)).
- Another `access` switches a held source
  ([switching who reads a source](#switching-who-reads-a-source)); an assignment that
  leaves `access` out keeps the source's access and bound.
- A `table` source answers `table_contract` in `knowledge.source.list` and `inspect`,
  as the last turn on the assignment's profile reported it: the contract, its `access`,
  `deletion_mode` and `permission_lag_s`, `checked_at`, and `kit_passed`, whether the
  turn's contract checks passed. The failed check and what it found (`kit_check`,
  `kit_detail`) are answered to a namespace admin alone, and the source's Contract
  section in the dashboard shows them. It is null before the first such turn, once the
  profile changes and for any other source
  ([check the table](../guides/document-worker-as-a-service.md#check-the-table)).
- The worker subject does not assign a source to itself
  (`SOURCE_WORKER_SELF_ASSIGNED`, 403), and only the subject that assigned a source
  changes it (`SOURCE_MANAGED_BY_REGISTRANT`, 403).
- Another worker subject, reader or connection is another source: `SOURCE_REPLACED`
  (409) says to remove it and assign the new one. Until the removal is cleared the name
  answers `SOURCE_RETIRING` (409): assign under another name, or retry under the same
  one later ([removing an assigned source](#removing-an-assigned-source)).
- While the agent has lent its namespace to another agent the assignment answers
  `SOURCE_WORKER_NAMESPACE_SHARED` (409), and while the namespace holds an assigned
  source `grants.share_agent` answers `NAMESPACE_HOLDS_ASSIGNED_SOURCE` (409).
- During a rolling upgrade it answers `OVERLOADED` (503, `retry_after_s` 30) until
  every process runs the build that stores it
  ([rolling upgrades](../architecture/rolling-upgrades.md), rule 81).

### Switching who reads a source

The subject that assigned a source switches who reads its copies by sending the
assignment again with the other `access`. The answer's `switch` says which way. The
copies at the previous home are retired, and the source's next turn, which starts once
they are gone, is a full one that sends every document to the new home. A second switch
while the first one's copies are being retired answers `SOURCE_RETIRING` (409). Until
every process runs the build that switches sources, a switch answers `OVERLOADED` (503,
`rollout_incomplete`).

- **To `mirrored` (narrowing)** applies at once: the namespace copies are no longer
  shown to every reader, on the replica that took the call at once and on every other
  within 30 seconds, even if the source is removed before they are retired. A copy
  the switch retired is not restored (`not_restorable`).
- **To `namespace` (widening)** lets every reader of the namespace read the copies, so
  it needs a confirmed preview. The preview answers `switch: widen`, the `copies` the
  source holds, of those the `access_stale` ones, the live grants made on the namespace
  itself (`readers`) whose holders then read them, and a `preview_sha256`. The
  assignment sent with that hash confirms it. Without it, the call answers
  `PRECONDITION_FAILED` (409, `reason: preview_required`). If a grant on the namespace
  or the source changed since the preview, the call answers `PRECONDITION_FAILED` (409,
  `reason: preview_changed`): preview again. The counts are not part of the hash, so
  ingestion between the preview and the confirm does not refuse it.

```bash
loom knowledge source assign --namespace docs --name notes --worker-subject sa:docs-sync \
  --reader pages --ref notes-1 --generation 1 --profile-digest <64 hex digits> \
  --selection selected --item page-1 --access namespace
```

```text
This widens who reads the copies: every reader of docs reads them once you confirm.
Copies now: 12.
Live grants on the namespace: 3.
Read by: every reader of the namespace.
To confirm: loom knowledge source assign --namespace docs --name notes ... --preview-sha256 <hash>
```

Sent without `--preview-sha256`, the command prints the preview's JSON on stdout and these
lines on stderr, writes nothing and exits 2. `--dry-run` prints the same lines and the
hash. A hash the change no longer matches prints "what the change does has changed since
its preview; run it again with --dry-run" and exits 2. In the dashboard, the source's
Edit assignment offers the same choice under "Who reads". Its review states what the
switch does, and a widening is saved with Confirm.

### Access counts

To a namespace admin, `knowledge.source.list` and `inspect` answer three counts for each
assigned source. Every other caller gets none of the three keys:

- `access_stale`: copies whose access list is past the source's bound now, so no reader is
  shown them (0 for a namespace source, left out when they could not be counted).
- `access_missing`: documents the last turn did not store for want of a usable list,
  because the worker read none, the server refused the one uploaded, or the worker found
  the list older than the source's lag and sent nothing of the document (`acl_stale` in
  its turn's counts).
- `withheld_n1`: documents the worker kept back because the server stored no lists or
  took no files.

A document not stored keeps the copy it had, with its earlier list, so it can be in both
`access_missing` and `access_stale`: once that list passes the bound, the copy is
withheld too. The worker ages a list on the same bound, so a row it found older than the
lag that has a copy is in both counts at once.

The source's row in the dashboard shows the non-zero counts, linking to the
[`LoomAccessListStale` runbook](../operations/alerts.md#loomaccessliststale) when copies
are withheld. `loom knowledge source list` prints them on stderr as
`notes: 4 copies withheld because their access list is older than its bound; 2 documents not stored because they have no usable list`.

`knowledge.source.list` and `inspect` show an assigned source to every reader of the
namespace with its items, `worker_subject`, `reader`, `max_documents`, `managed_by` (the
subject that assigned it), its `sync` and its `uri_prefix`
([the start of its copies' addresses](#searching-one-source-and-reading-a-copy-by-its-id)).
The dashboard lists it with "Synced by",
"Managed by" and its status, and offers a writer of the namespace Sync now, the subject
that assigned it Edit assignment, Pause or Resume and Retire, and a platform admin Retire
([a worker source's row menu](#document-sources)). `knowledge.source.sync_now` records a
request, and the worker subject's next turn runs at once. The subject that assigned the
source pauses and resumes it with `knowledge.source.update` (`paused`), and every reader
of the namespace sees `paused` on its list entry:

```bash
loom knowledge source update --namespace fleet-scout --name notes --pause
```

```text
notes: paused. Its copies are withheld after 2030-01-02T00:00:00+00:00 and deleted on 2030-01-09T00:00:00+00:00 unless it is resumed and verified.
```

Nothing verifies a paused source, so its copies stop being served at the first time and
are deleted at the second; a source that holds no copy answers "Nothing is stored for
this source." `--resume` answers "Stored copies are kept."; it needs the admin role on
the namespace, as assigning the source does, where a pause needs writer. A paused source
refuses `sync_now` with `SOURCE_PAUSED` (409), and the command prints the command that
resumes it. A pause and a resume answer `OVERLOADED` (503, `rollout_incomplete`,
`retry_after_s` 30) while a live server runs a build that does not store the
assignment's worker subject, or no heartbeat has been read
([rolling upgrades](../architecture/rolling-upgrades.md), rule 81).

Only the subject that assigned a source changes its assignment, by sending all of it
again from the API, the CLI or the dashboard. On the dashboard that subject, with the
admin role on the namespace, opens **Edit assignment** in the source's row menu. The
dialog reads the assignment as `inspect` answers it to that subject, says who syncs the
source and how its items are read, and edits two things: the document ids, one a line
(for a `listed` source, its one container), and the document limit. An id is sent as
typed, and a list the server would refuse whole is named under the field: no id, more
than 1,000, a repeated id, an id over 2,048 bytes or one that holds a control
character. **Review** sends the assignment to the preview and shows who will read the
copies, whether a copy is stored, whether documents that appear in the container later
are imported, and how many documents are named, added, removed and kept. **Save** sends
the reviewed assignment and nothing else; any edit asks for a new review, and a review
that answers no change, or a source that no longer exists, offers no save. The
assignment makes a source that is not there and takes no condition that it is, so a
source removed between the review and the save is assigned again under a new id, and
the dialog says so. The worker
subject, reader, connection, generation, profile, selection and pause go back as they
were read and are not edited there. Where the dialog cannot read the whole assignment
it changes nothing and names `loom knowledge source assign`. On a server that knows no
preview it says so, offers no save and changes nothing.

#### What update changes on a worker source

Beside `paused`, `update` takes an assigned source's [card](#source-cards), its
[secret policy and allow patterns](#secret-screening), its
[`rate_budget`](#a-sources-upstream-rate), its
[`discover_org_wide`](#org-wide-and-link-shared-copies-in-search), its
[`group_evidence`](#org-identity-source), its [link profile](#link-profiles) and, on a
mirrored source, its `reads_as`. A
source worker's own registration takes only `paused`, its card and its secret policy and
allow patterns. Any other change is refused: with the field's own refusal where one
answers first (`BAD_CONFIG` for `mine_decisions: true`, for example), and otherwise with
`SOURCE_WORKER_OWNED`, as the other source operations refuse the source. The design is in
[document sources](../architecture/document-sources.md#a-source-a-worker-syncs-for-an-agent).

#### A service account's source in a shared namespace

A team's shared index, such as public documentation, has no agent: an operator runs the
worker under a service account, and every reader of the shared namespace reads the
copies. Assign the source in that namespace to the service account's subject:

```bash
loom knowledge source assign --namespace team-docs --name handbook \
  --worker-subject sa:docs-sync --reader pages --ref docs-1 --generation 1 \
  --profile-digest <64 hex digits> --selection listed --item space-1
```

- The namespace is a shared one: not an agent's own (`SOURCE_WORKER_NAMESPACE`, 422),
  not a person's own (`PERSONAL_NAMESPACE`, 422) and active (`NAMESPACE_INACTIVE`, 422).
- Every reader of the namespace reads every copy. Assign a source there only when all
  of them may read all of its upstream; otherwise keep it a source a person owns.
- Give the service account's token the `writer` role on each namespace it syncs: the
  turn's `put`, `stored` and `commit` name the namespace. A claim offers no source in a
  namespace the token does not write, so no turn of a source assigned there starts: its
  row keeps the `sync.status` and `sync.last_synced_at` of its last turn, both empty
  when it ran none.
- Name a service account. Only a service account calling as itself is answered a turn,
  and `worker_assign` cannot tell what a subject string names, so a source that names a
  person is stored and never synced.
- One claim offers the service account its sources in every namespace of the org that
  its token writes, of 2,000 at most that name it. Run a second worker under another
  subject for more.
- The subject that assigned the source removes it, with `loom knowledge source remove`
  or the dashboard's Retire, and its copies go with it.

#### Turns

The worker subject syncs the source in turns: `knowledge.source.worker.claim`
(experimental) answers the next due source assigned to the caller, with a claim that is
the bearer secret of that turn, and `knowledge.source.worker.commit` (experimental)
records its progress and its outcome. Only the worker subject's own token is answered a
turn; any other caller is answered `status: none`, as a worker with nothing due. A
commit whose turn ran past `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, or whose source
was changed, paused or removed since the claim, answers `CLAIM_LOST` (409): claim again.
The worker package runs these turns for an agent beside an account host, through the
host's tool channel alone:
[a document worker beside an account host](../guides/document-worker-beside-a-host.md).
It runs them for a service account as a process an operator deploys, over `POST /v1/{op}`:
[a document worker as a service](../guides/document-worker-as-a-service.md).

A turn paces its reader's steps (a page of the listing, a fetch, a removal or move
check) to a share of the worker connection's
[upstream budget](../architecture/upstream-budgets.md#remote-holders), which every turn on
the connection splits. It counts a step as one call, and a step that sends more than one
request sends the rest at the reader's own pace. Every claim lists `budget_reservations`
in `server_features`. A claim that sends `budget_want_rps` is answered the turn's share
in `budget`: `rps` calls a second for `ends_in_s` seconds, `paused_for_s` while the
upstream asked every caller to wait, and `declared` when a namespace admin declared the
source's rate. `put`, `stored` and `commit` renew the share when they send
`budget_want_rps`, and `knowledge.source.worker.renew` (experimental) renews it between
them, writing nothing of the turn. `put`, `commit` and `renew` may report the upstream's
rate-limit answers the turn met in `rate_limit_answers`, which pause every caller of the
connection as the upstream asked, and the turn's last commit releases the share. A
worker that sends none of these fields paces as its readers do.

Inside a turn the worker subject uploads each document with
`knowledge.source.worker.put` (experimental) and reads what Loom holds with
`knowledge.source.worker.stored` (experimental). A document from an assigned source is
an ordinary document of the namespace: every reader finds it with `knowledge.search`
and reads it with `knowledge.get`. It is stored as `source_class` `imported` under the
sync worker's actor, with the tags `source:<name>` and `source-id:<id>`, the host's
document id, revision and link in its metadata, and the worker subject that uploaded it
as `source_worker_subject`. An imported document is never mined into memories. `put`
answers `stored`, `unchanged`, `too_large` (a text over 4,000,000 bytes), `over_cap`
or `over_budget`, and 409 `SOURCE_ADDRESS_TAKEN` when a document the source does not
own is at the document's address. A worker whose claim lists `put_batch` in
`server_features` can upload up to 500 documents in one call with
`knowledge.source.worker.put_batch` (experimental), and send a document type the
deployment's extractor converts, such as a PDF, as its bytes. Each entry is decided as
its `put` would be, except that a new revision of a copy's text, or a list due a
refresh, is written whole and answers `stored` where `put` rewrites the row alone and
answers `unchanged`. Each entry is written whole or not at all, and the call stops at the
first entry that fails: that entry answers `failed` with its error code and every later
one `not_attempted`. A call sent again with its idempotency key answers what the first
answered and writes nothing
([a worker subject's turn](../architecture/document-sources.md#a-worker-subjects-turn)).

A `put` or a `put_batch` entry may carry the links the document declares, up to 200
objects of a `relation`, a `target` and optional string `attributes`, and its facets, up
to 32 fields of string values. The copy's document row keeps each well-formed link and
up to 50 values a field in its metadata, as `entry_links` and `entry_facets`, within 64
KiB of links and 16 KiB of facets; its chunk rows keep neither. The answer counts what
was left out in `links_invalid` and `facets_invalid`, and the document is stored either
way; an answer that stores no copy, such as `too_large`, counts none. Under the source's
profile, the copy's derive states each link as a `declared` link (asserter
`field:links`, trust origin `entry` and field `links`), checked against the relation
registry, and reads each facet field by the facet rule of its id. The answer counts what
that derive did not store too: `links_invalid` adds the links it held back, for a target
that holds a contact, a person while `person_edges` is off or an entry that names no
link, and those of a mistyped attribute or address; `links_refused` counts by reason the
links the registry refused, `links_capped` those past the item's link cap, and
`facets_dropped` the facet values it dropped. The worker adds them to its turn's counts,
and the source's sync block shows them
([links and facets](../guides/document-worker-as-a-service.md#links-and-facets)).

A `put` of new text under an address a
[required regression suite](regression-suites.md#a-document) covers answers 409
`CHECKS_REQUIRED` and stores nothing. The worker counts the document `failed` and goes
on, and `knowledge.source.list` and `inspect` list it in `sync.checks_held`, with the
copy's address, the suite and the `content_sha256` to record results for, and count it
in `sync.checks_held_total`, as for [a source Loom syncs](#syncing-a-source). The entry
shows what the suite said at the document's last held upload. An administrator of the
namespace records passing results for the hash, and the next listing that names the
document stores it and removes it from the list: the source's next full listing, or at
once after `knowledge.source.sync_now` with `full: true`. A document that leaves the
source leaves the list when the next full listing completes.

A commit's `observations` report documents the host no longer serves: `gone`, `denied`
or `absent`. Loom retires those copies before it records the commit, and the answer's
`retired` counts them. `absent` is accepted only from a full turn whose listing
completed and listed at least one document, so a listing that failed or came back empty
removes nothing. A turn that ends with `access_revoked` retires every copy of the
source once its last commit is recorded, the observed ones among them, so legal holds
that cannot be read delay neither the commit nor its `revoked` status.
`knowledge.source.list` shows how many copies the last turn retired as `sync.removed`.

A full turn that would retire more than a share of the source holds the retirement. When
the listing no longer names more than `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` of the
source's copies (default 0.10, a tenth), Loom applies none of the turn's `absent`
observations: the copies stay and are served as before, and the commit answers the
number it held as `absent_held`. The turn still ends `ok` and renews
`sync.verified_at`, its uploads go on, and its `gone` and `denied` observations are
applied and not counted in the share. A source of fewer than 20 copies is not held, and
the setting at 1 holds nothing.

`knowledge.source.list` and `inspect` show a held retirement in `sync`:

| Field               | Meaning                                                                                                                       |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `sync.absent_held`  | The number of copies the last full listing no longer named and Loom did not retire.                                           |
| `sync.copies`       | The number of copies the source held when that count was taken; 0 when nothing is held.                                       |
| `sync.last_full_at` | When a full listing last completed. A listing that named no document leaves a held count, which is then older than this time. |

Every full turn whose listing completes, names at least one document and whose worker
checked which copies it no longer names (`absence_checked` on its last commit) decides
again, so a listing that recovers clears `sync.absent_held` by itself, and one that
comes back empty leaves it. A turn whose time ended during that check (`absence_cut` on
its last commit) decides nothing: it keeps the count, and `sync.cut_reason` reads
`absence_check`. Nor does a full listing that ends in a turn that resumed it, which
compares no copies, or one from a worker that does not say its check ran: the count
stays until a full turn that lists the source from its start checks again. A turn
whose reader retires nothing by absence, as a table read with `deletion_mode: column`,
clears the count: no listing of that table reports those copies again.
When the documents did leave the source, the subject that assigned it, or a platform
admin, accepts the loss:

```bash
loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
```

`accept_absent` on `knowledge.source.sync_now` asks for a full turn and replaces a
request that waits. The one turn that starts with it retires every copy its listing no
longer names, whatever share of the source they are; the turn after it is held to the
share again. A turn that starts with it and ends with `absence_cut` retires nothing and
answers it all the same, as any turn whose listing completes: `sync.requested_at` is
empty again, `sync.absent_held` and `sync.copies` keep their counts, `sync.cut_reason`
is `absence_check`, the `HELD` line below says that the last turn ran out of time, and
the next turn waits the source's interval. Send the acceptance again once
`sync.cut_reason` reads `absence_check`: the turn it starts lists the source and runs
the check again. When that turn ends with `absence_check` too, the check does not fit
in one turn: narrow the profile's filter so the listing names fewer documents, raise the
source's `max_documents` when the source is at its limit, or give a turn more time
(`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`), before you send it again
([a page that moved](../guides/document-worker-as-a-service.md#a-page-that-moved)).
Anyone else who sends it, a namespace administrator included, is answered
`SOURCE_MANAGED_BY_REGISTRANT` (403). `loom knowledge source list` prints its JSON
answer, and one line per held source on standard error:

```text
HELD handbook: 500 of 1000 documents are no longer listed and were not retired. Check the source, then accept the loss: loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
```

After a turn whose absence check was cut, the line adds, before `Check the source`:

```text
The last turn ran out of time before it checked them, so an acceptance it started with retired nothing.
```

An assigned source's `sync.status` says who acts next:

| `status`            | `reason`                                                                  | Meaning and remedy                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------- | ------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ok`                |                                                                           | The last turn listed everything. `unconverted_reasons` counts documents left out: `over_cap` (the source is at `max_documents`: raise it where the source was assigned) and `over_budget` (the model gateway refused the embedding call for the namespace's identity).                                                                                                                                                |
| `importing`         |                                                                           | A listing stopped part-way; the next turn goes on at once. Nothing to do.                                                                                                                                                                                                                                                                                                                                             |
| `needs_reconnect`   |                                                                           | Reconnect the account where it was connected, then assign the source again or run `sync_now`.                                                                                                                                                                                                                                                                                                                         |
| `blocked`           | `server_off`                                                              | The connection was turned off for this agent: turn it on, then run `sync_now`.                                                                                                                                                                                                                                                                                                                                        |
| `blocked`           | `mapping_changed`                                                         | The connection's tools changed or are no longer allowed: check the connection's tool policy, approve the mapping again, then run `sync_now`.                                                                                                                                                                                                                                                                          |
| `blocked`           | `api_version_changed`                                                     | The upstream reports another API version than the mapping was reviewed against (`sync.api_version_held`): mount the profile reviewed for it beside the assigned one, qualify it with `sync_now` (`qualify`, `profile_digest`), then assign the source its digest.                                                                                                                                                     |
| `blocked`           | `tool_not_allowed`                                                        | The connection is not allowed for this agent: allow it, then run `sync_now`.                                                                                                                                                                                                                                                                                                                                          |
| `blocked`           | `exclusions_unreadable`                                                   | The source's exclusion list cannot be decoded, so no turn starts: write it again with [`knowledge.source.exclude`](#excluding-documents-from-a-source).                                                                                                                                                                                                                                                               |
| `failed`            | `rate_limited`, `upstream_unavailable`, `timeout`, `protocol`, `internal` | Retried by itself, each wait twice the last up to six hours (`sync.next_due_at`); `sync_now` retries at once. For an `internal` that repeats, the worker's log names the code each such turn ended on (`source turn failed`): `MODEL_ENDPOINT_INSECURE` is an embedding call Loom does not send for its endpoint, see `model_endpoint_insecure` in `/v1/health` ([monitoring](../operations/monitoring.md#v1health)). |
| `upstream_disabled` | `upstream_disabled`                                                       | The upstream's admin turned its API off; `sync.disabled.action` says what to do. No turn starts until `sync_now` after the API is back on.                                                                                                                                                                                                                                                                            |
| `revoked`           |                                                                           | Access was withdrawn at the provider. `sync_now` starts no turn: assign the source again.                                                                                                                                                                                                                                                                                                                             |

`sync.verified_at` is when the worker subject last read the source without an error, and
`sync.next_due_at` when its next turn is due, empty while the source waits for a person
or is paused. `sync.cut_reason` is `reader_bound` after a listing that stopped part-way,
`rate_limited` after a turn that failed on a rate limit, `absence_check` after a turn
whose time ended inside the absence check of its complete listing, and empty otherwise
([which bound cut a turn](../architecture/document-sources.md#which-bound-cut-a-turn)).

`sync.failed_reasons` says why the last turn's `failed` documents failed, documents by
reason: the fetch's code (`protocol`, `denied`, `not_found`, `upstream_unavailable`,
`timeout`), `follow_up_failed` when a follow-up call of the fetch failed, `invalid_text`
for a text that is not UTF-8, or Loom's refusal of the upload (`checks_required`,
`source_address_taken`, `validation_failed`). It is empty for a worker that does not
report reasons and for a mirrored source, whose counts are shown to none. A document
whose fetch, or a follow-up call of it, failed with `upstream_unavailable` or `timeout`
may read at the next pass, so the worker lists its page again at the next turn, a minute
later, three turns at most until its checkpoint moves, and the source shows `importing`
meanwhile. A full listing kept on any page but its first that way spans turns, so that
pass retires no copy its listing left unnamed. Three such failures in a row end the turn
`failed` with that code, a follow-up's counted under `follow_up_failed`
([what is counted](../architecture/source-mapping.md#the-engines-turn)).

#### Identity turns

A namespace administrator turns a source's identity stream on by assigning it with
`identity_stream: true` (`loom knowledge source assign --identity-stream`);
`identity_kind` (`--identity-kind`, default `person`) names the
[entity kind](../architecture/access-lists.md#identity-stream) its users are recorded as,
a kind the namespace's ontology defines. A call that leaves either out keeps the held
source's value, and `knowledge.source.inspect` answers both. The worker then also claims
identity turns for the source when its backend reads users and groups (the backends the
worker package ships read none): its claim lists `identities` in `kinds` and sends
`budget_want_rps`, the claim answers `turn_kind: identities`, and the worker reads the
source's users and groups and sends them in pages with
`knowledge.source.worker.put_identities` (experimental), at most 1,000 users and 500
groups with 50,000 members in all a page, the last page with `done`.
An identity turn draws on the source's upstream budget under its own method class,
`identity`, and starts before a due document turn. One runs half the source's bound
after the last whole one; a budget that grants nothing, or a turn that did not end
whole, waits longer.

- Each user becomes an entity record of the source's namespace, keyed by the upstream
  id, with the user's address as its contact match value only when the upstream
  verified it. `users_status` answers `kind_unknown` while the namespace defines no
  such kind, and `records_pending` while records cannot be written; the next turn sends
  them again.
- On a mirrored source each group's members are stored with the turn's start as the
  time they were read. An access list that names the group admits them while that time
  is within the source's `permission_lag_bound_s`, and nobody after, or once the stream
  is turned off. A group sent with `complete: false` admits nobody, and the worker
  sends a group of more than 20,000 members that way: a page with a larger group, or
  with a member longer than 320 characters, is refused (`VALIDATION_FAILED`). A group
  past the bound of 50,000 on one source's groups is not stored.
- The last page of a turn counts the readers in more of the source's groups than
  `LOOM_KNOWLEDGE_IDENTITY_MAX_GROUPS_PER_READER`: a group entry of that source no
  longer admits them, only an entry that names them. Until a source's first count, no
  group entry of it admits anyone. The last page of a turn that sent every user and
  group (`complete: true`) first retires the groups the turn did not send.

`sync.identities` shows the identity clock of such a source: `read_at`, when the last
whole turn started; `status` (`ok`, `partial`, `rate_limited`, `failed` or
`no_identity_reader`); the users and groups the last turn sent; `users_status`, how it
recorded its users; and `due_at`. A turn is `failed` from its claim until its last page
lands, with the users and groups it sent so far: one whose last page never lands waits as
a failed one before the next identity turn, and the source's document turns run
meanwhile.

#### The reader's report

The last commit of a turn, the one with `done`, may carry what the worker's reader
reports: `reader_options`, the options its profile sets, and `reader_stats`, what it
counted during the turn. `knowledge.source.list` and `inspect` answer the first as the
source's `reader_options`, null until a turn reports it, and the second as
`sync.reader_stats`. An earlier commit of the turn stores neither, and a reader that
reports nothing sends neither. The
[sitemap reader](../guides/document-worker-as-a-service.md#the-readers-report) reports
both.

Loom stores them as the worker sent them, within bounds: at most 16 keys a map, each a
lower-case letter and then up to 39 lower-case letters, digits or `_`. A count is a
whole number of 0 or more. An option is null, a boolean, a whole number from 0 to
10,000,000, a text of at most 200 characters, or a map of those without null, and
`reader_options` holds at most 4,096 bytes of JSON. A commit over a bound answers 422
and records nothing. A `done` commit without one of them keeps what an earlier turn
sent. A server that does not read the fields records the rest of the commit and names
them in `ignored_args`.

`loom knowledge source list` prints one line per assigned source that reported its
options, on standard error after its JSON answer. A nested option prints as its first
value with the rest in parentheses, and an option that is off is left out:

```text
handbook: reader options: sitemap_path=/sitemap.xml, max_pages=5000, delay_ms=200, path_tag_segments=1, follow_redirects=same_origin, markdown_alternate=suffix (.md, index.md)
```

On the dashboard, **Edit assignment** words them under who syncs the source: where
Markdown sources are read from, whether one redirect on the site is followed and whether
a leading note is removed, then every other option the reader reported as
`name: value`. Before a sync reports them it says that they are shown after the first
sync, for a reader that reports them.

#### What converted HTML left out

A worker reader that converts HTML, the sitemap reader, a mapping whose fetch is
`text/html` and the table reader for an `html` row, keeps headings, nested lists, code
blocks and tables, and leaves out scripts, styles, navigation, images and embedded media
([HTML conversion](../architecture/source-mapping.md#html-conversion)). Once the
conversion of a page the turn fetched left an element out, each commit of the turn
carries the turn's total so far, by kind, and `knowledge.source.list` and `inspect`
answer the last commit's counts as `sync.dropped_elements`, such as
`{"script": 3, "img": 12}`. A page whose `<lastmod>` or revision did not change is not
fetched, and counts nothing. A table inside a table cell counts as `table_in_cell`: the
cell keeps its text. The map is empty for a turn that fetched no page or whose pages
left nothing out, for a worker that does not count, and for a mirrored source, whose
counts are shown to none. A commit that names a kind Loom does not count answers 422 and
records nothing.

#### What a worker's field profile lets leave

A worker profile may hold a field profile: the paths of an upstream record its worker
keeps, and how it redacts them (`domain`, `mask` or `drop`) before the record leaves the
worker. Nothing else of the record reaches Loom, and a record the profile cannot be
applied to is not sent ([field profiles](../architecture/mcp-source-worker.md#field-profiles)).
The last commit of each turn carries what the profile did, and `knowledge.source.list`
and `inspect` answer it as `sync.fields`: `dropped`, the fields left out, `redactions`,
the values redacted by form, and `refused`, the documents not sent, which also count in
`sync.unconverted_reasons` as `profile_refused`. `sync.fields` is null for a turn
without a profile, and for a mirrored source, whose counts are shown to none.

A changed field profile changes the profile digest the source is assigned on. Each
commit names the digest of the field profile its reader reads through, and from the
first commit that names another one `sync.profile_changed` is true: some copies may
still hold what the earlier field profile let leave. A full listing sends a document
again only when its field profile changed, since the revision a copy is stored at folds
in the field profile alone, so a profile digest that changed for another reason, such
as a tool definition pinned again, sends nothing again and sets no mark. The mark clears
once a full listing that reads through the new field profile completes with every
document it listed sent again or already current, over every turn the listing spans,
and with an absence check that ran to its end and every copy it found absent retired.
A document refused, failed, too large or not stored in any of those turns, a listing
that ran no absence check, an absence check the turn's time cut, or a retirement the
share guard holds keeps the mark until the next full listing. A listing resumed from a
checkpoint runs no absence check, so a rewrite of more documents than one turn sends
clears the mark at the next full listing after it.
`knowledge.source.worker_profiles` lists the field profile the operator states for each
profile in the routes file (`fields`, with `keep` and `redact`), for the administrator
who approves it, and the dashboard's **Worker profiles** dialog shows it under **What
leaves the worker**; the worker applies its own configuration whatever the statement
says.

#### Searching one source and reading a copy by its id

A copy's `source_uri` is `source-doc:<source id>:<sha256 hex of the document id>`: the
source's id, then the SHA-256 of the host's document id, taken over its UTF-8 bytes and
written as 64 lower-case hex digits. `knowledge.source.list` and `inspect` answer the
part before the hash as the source's `uri_prefix`, and `loom knowledge source list`
prints it with the rest of the entry. Every other source answers `""`: its documents
keep their own addresses.

| Example                   | Value                                                                                                              |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| The source's `uri_prefix` | `source-doc:11111111-2222-4333-8444-555555555555:`                                                                 |
| The host's document id    | `page-1`                                                                                                           |
| The copy's `source_uri`   | `source-doc:11111111-2222-4333-8444-555555555555:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255` |

A caller that stored a host's document id reads its copy with `knowledge.get` at that
address, with no search and no listing. Passing the prefix as `uri_prefix` filters
`knowledge.search` or `knowledge.list` to the source:

```bash
loom call knowledge.get --namespace fleet-scout \
  source_uri=source-doc:11111111-2222-4333-8444-555555555555:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255
loom call knowledge.search --namespace fleet-scout query="high water" \
  uri_prefix:='["source-doc:11111111-2222-4333-8444-555555555555:"]'
```

The filter is a primary-key range, as every `uri_prefix` is ([searching](#searching)).
The range holds the source's copies and none of another source's: a source assigned
again under the same name takes a new id, so a new prefix. A document a member wrote at
an address of that form is in the range too, and its hit's `synced_from` is `null`.

#### How long an unverified source's copies are served

An assigned source's copies are served for a bounded time after `sync.verified_at`, or
after the source was created when no turn ever ended without an error:
`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_MAX_AGE_SECONDS`, seven days (604,800 seconds) at the
default and never under one hour. Past it the retirement worker
(`knowledge_source_retire`) retires the copies the source wrote, and only those: a
document a member of the namespace wrote is never retired, whatever its address or tags.
The source stays in the namespace with its name and status, and `sync.copies_expired_at`
says when its copies went. The dashboard's row says "Copies removed" with how long the
connection went unchecked, until a turn ends after it.

Loom stops serving the copies earlier, and deletes nothing: after
`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`, 36 hours (129,600 seconds) at the
default and never under one hour, or after the bound above when that is the smaller.
From then on a copy answers as a document that does not exist:

- `knowledge.search`, `knowledge.list` and every answer built from the chunks leave it
  out.
- `knowledge.get`, `knowledge.outline` with its read of one section, and
  `GET /v1/knowledge.download` answer "not found".
- A citation check answers `missing` for it, `knowledge.dataset_get` and
  `knowledge.dataset_approve` answer `found: false`, and `knowledge.query` does not read
  it.
- `knowledge.dedup_list`, the documents `knowledge.inspect` names and the documents a
  draft of `namespace.tune` names leave it out. The totals of `knowledge.inspect` and the
  counts of a draft still count it, because it is stored.
- `knowledge.reads` reports the `knowledge.get` calls at its address as it does for an
  address that holds no document.
- `namespace.worklist` lists an open report about it with no address.

The copies are served again when a turn ends without an error, with nothing uploaded or
embedded again. A document a member stored under the source's address prefix is withheld
with them. An erasure still covers a withheld copy.

The source list says what follows from the last verification. For each assigned source,
`knowledge.source.list` and `knowledge.source.inspect` answer in `sync`:

- `copies_withheld_at`: when its copies stop being served unless the worker verifies the
  connection first.
- `copies_delete_at`: when they are deleted unless it does.
- `copies_withheld`: how many of its copies are withheld now, present only between those
  two times, and 0 when the source holds no copy.
- `verified_gap_seconds` and `outside_bound`: the seconds between its last two verified
  turns, and `withhold` or `delete` when that is longer than the bound past which its
  copies are withheld or deleted, so the source loses them between every two turns.

`knowledge.source.list` also answers `copy_counts.withheld_sources`, how many of the
namespace's sources are between the two times. `loom knowledge source list --namespace
<ns>` prints the same answer as JSON. Both times follow the two settings as they are when
the call is made. For up to 30 seconds after a worker verifies a source, the list can
show it as served while a search still leaves its copies out.

In the dashboard, a withheld source's row reads "Copies withheld" where a source that
waits for nobody reads "Synced", and says under it how many copies are withheld, since
when nobody verified the connection, and when they are deleted unless the worker verifies
them. A source that waits for a person keeps its own badge and shows the same line. A
source whose turns arrive less often than a bound says so under its row, below that line.
The Documents page's **Sources** button carries a warning mark, and its name says how many sources
have withheld copies. The section opens from the address: `/documents?namespace=<namespace>&sources=open`.

The bound covers three cases:

- A worker that stopped: nothing ends a turn, so nothing renews `verified_at`.
- A connection that waits for a person (`needs_reconnect`). An upstream that withdraws
  the account's access reaches Loom as `needs_reconnect`, so the bound is how long those
  copies are served.
- A source blocked by a changed mapping (`blocked`, `mapping_changed`): every source of
  that connection expires together when the mapping is not approved within the bound.

An agent that is parked, or a source that is paused, for longer than the bound loses its
copies the same way. A source at its document limit whose turns end without an error
keeps them: `over_cap` and `over_budget` are counts, not errors. An embedding call not
sent for its endpoint is an error (`MODEL_ENDPOINT_INSECURE`): a source whose turns keep
ending on it loses its copies the same way.

What an expiry costs is one import: the worker subject's next turn lists everything, and
each document is converted and embedded again. Nothing else is lost, and nobody has to
act in Loom. No turn starts while the retirement worker still holds the expiry, which it
clears as it does a removal: once no copy is live and the expiry is older than one sync
turn's bound plus 60 seconds. After that the next turn starts as soon as the worker runs
and the connection works. The retirement worker queues a source's expiry within the
bound plus one sweep of the assigned sources, which reads up to 1,000 of them a pass. It
retires the copies when its queue reaches the source, at most 40 sources a pass, so
sources that expire together lose their copies over several passes,
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS` apart.

Seven days means that access withdrawn upstream, which the worker never observes as
such, is served for about a week, and that an agent parked over a weekend keeps its
copies. Lowering the setting expires, on the retirement worker's next sweep, every
source not verified within the new value, and each of them is imported again.

Keep the bound above `LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` (one day at its
default) plus one turn's bound (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`) and one
sweep. A source with `selection: listed` and `changed_since: false` lists its container
whole in one turn per full interval, and only a turn that ends without an error renews
`verified_at`. At a bound equal to that interval or under it, such a source expires
although nothing is wrong, and it holds no copy until its next turn imports everything
again. So a bound of one day suits a deployment whose workers never stop only with the
full interval set under it, and a full interval raised to the bound needs the bound
raised first.

Change the value on the deployment's own counts, which the worker stores with each pass:
`expired_silent` (the worker stopped), `expired_waiting` (a person must act) and
`silent_over_day` (sources inside the bound that nobody verified for a day). A platform
administrator reads the newest pass and the reading over 28 days with
`loom workers status --worker knowledge_source_retire`, on the dashboard's Health page,
or from `GET /v1/admin/workers.status`
([how the scan works](../architecture/document-sources.md#copies-of-a-connection-nobody-verified)).

A namespace's readers see their own sources. `sync.silent` on `knowledge.source.list`
and `knowledge.source.inspect` is true while an assigned source is not paused, its last
turn ended `ok` or `importing`, and nobody verified it for more than a day: its copies
are still served. The list's `copy_counts` holds `silent_sources`, how many of the
namespace's assigned sources are silent, and `expired_sources_week`, how many lost their
copies to the bound within the last seven days.

#### Removing an assigned source

`knowledge.source.remove` (`loom knowledge source remove`) takes an assigned source and
its copies out of the namespace. Only the subject that assigned it, or a token that
wields `platform_admin`
([who wields platform_admin](../architecture/security.md#who-wields-platform_admin)),
removes it; anyone else, the namespace's administrator
included, is answered `SOURCE_MANAGED_BY_REGISTRANT` (403).

```bash
loom knowledge source remove --namespace fleet-scout --name notes --confirm notes
```

`--confirm` is the source's name typed again; without it nothing is sent. The call
stops the source, then retires its copies for up to 20 seconds and answers
`{name, documents_pending}`, where `documents_pending` is the number of copies still
live. What is removed, and when:

- The copies the source wrote, and only those: a document a member of the namespace
  wrote is never retired, whatever its address or tags. They always go: restorably
  without `--delete-documents`, for good with it (with `--reason` and `--requester`).
- With `documents_pending` 0, no search or read returns a copy from the moment the call
  answers. That is the case for a source of up to about 5,000 copies with no sync in
  flight.
- Otherwise the retirement worker (`knowledge_source_retire`) retires the rest, and none
  is returned after at most one sync turn's bound plus one retirement pass: 600 seconds
  plus 900 seconds at the default settings. A retirement worker that found its queue
  empty sleeps its idle interval before its next pass, so the bound is that interval
  when it is the longer one: `LOOM_KNOWLEDGE_SOURCE_SYNC_IDLE_INTERVAL_SECONDS`, 1800
  seconds at the default settings.
- The name stays taken until the retirement worker (`knowledge_source_retire`) clears
  the removal: no copy is live and the removal is older than one sync turn's bound plus
  60 seconds (660 seconds at the default settings). Until then a source of that name
  answers `SOURCE_RETIRING` (409). After it the name is free, and a source assigned
  under it is a new source that owns none of the old copies.

Each page of retired copies writes one `knowledge.delete` audit row with the source's
id, the count and the reason. When the namespace's sources are retired with the
namespace, an assigned source's copies are queued the same way.

### Retention of a source

A namespace admin sets how many days a source keeps each document after the item's own
time: a meeting's start on a `recording` source, a file's or page's last change on
`gdrive`, `notion` and `linear`, a thread's last message on `slack`, an issue's last
change (`updated_at`) on `github`, so an old issue with a new comment is kept, and the
upload's `modified_at` on a source assigned to a worker subject. A document past it is
deleted for good with the decisions mined only from it (a decision a person kept stays,
marked 'Source gone'), cannot be restored, and is never fetched again. A document with no
item time is never deleted by retention. Retention applies to a source whose copies live
in the namespace: a shared source, and a source assigned to a worker subject with
namespace access (a worker, mapped, table, push or feed source), whose retention reaches
every document.

A source assigned to a worker subject also takes a first-run window: how many days
before the source was added its worker reads items. An item older than that, with no
copy stored, is neither fetched nor stored; `0` reads only items from after the source
was added, and no window, the default, reads every item. The window deletes nothing
already stored and is in force at once. It is set with `loom sources retention
--backfill-days N` or `--backfill-all`, `backfill_days` and `backfill_all` on
`knowledge.source.set_retention`, or **First run reads back (days)** in **Privacy and
retention…**, where an empty field reads every item. How the floor, the gate at upload
and the retirement work is in
[source governance](../architecture/source-governance.md#assigned-sources).

What it reaches is its scope: `discussions` (meeting transcripts; the default on
`gdrive`, where it reaches Meet transcripts and leaves other files) or `all` (every
document; `notion`, `linear` and `github` need it named). Below the source's own
retention, namespace and org retention still apply, counted from when Loom stored the
copy; `effective_retention` on `knowledge.source.list` and `inspect` names the one that
deletes first.

A change that deletes nothing (a longer retention, or none) is in force at once. One that
deletes stored documents is previewed, confirmed with the source's name and the
preview's hash, and waits one hour as a pending change, which a namespace admin cancels
with `cancel_pending`:

```bash
loom sources retention --namespace legal --name board-calls --retention-days 30 --dry-run
loom sources retention --namespace legal --name board-calls --retention-days 30 \
  --confirm board-calls --preview-sha256 <the hash the dry run printed>
loom sources retention --namespace legal --name board-calls --cancel-pending pc_31
loom sources show --namespace legal --name board-calls
```

`loom sources` is the Python SDK's CLI, signed in with `loom login`. A source can start
with a retention: `loom knowledge source add --retention-days 30` (and
`--retention-scope`), or **Delete automatically** in the dashboard's add form. In the
dashboard a namespace admin changes it with **Privacy and retention…** in the source's
row menu, which previews the counts and asks for the source's name before a change that
deletes documents. Each source's row shows its retention, or what keeps its documents
without one while no deletion is pending ("No retention: kept while Drive has them"), and
its pending deletions, with
**Cancel** for an admin; Source details summarise the same.
A document under a legal hold is not deleted until the hold is released; the hold's
answers count such documents (`conflicts.past_retention`). In Recently deleted, a
document past its source's retention offers no restore, since the next pass would delete
it for good.

A source whose retention or legal holds Loom cannot read is `blocked`: it reads, writes
and deletes nothing until they read again. Setting the retention again, on or off,
rewrites an unreadable setting; Loom saves no value the admin did not pick. A sync
request checks the holds again. The design,
including the preview hash and the pass, is in
[source governance](../architecture/source-governance.md).

### A source's upstream rate

Every request a source's client sends draws from its credential's
[upstream budget](../architecture/upstream-budgets.md): each kind of request runs at the
upstream's documented rate, else at a rate learned from its answers. A namespace admin
may declare the rate instead, when the upstream's real limit for this credential is lower
than documented or the credential serves other callers too:

```bash
loom knowledge source update --namespace team-docs --name wiki --declared-rps 2
loom knowledge source update --namespace team-chat --name chat \
  --declared-rps 0.5 --class-rps conversations.history=0.8
loom knowledge source update --namespace team-docs --name wiki --no-rate-budget
```

`rate_budget` holds `declared_rps`, the requests a second of every kind of request the
source's client sends; `burst`, how many may go back to back; and `classes`, a rate per
method class of the kind's client, which a chat source's client has one of per method. A
class `classes` names runs at its own rate, and every other at `declared_rps`, else at
its documented rate, for every request the source sends: its sync turns, the ops on it,
its live search legs and the probes of the add that sets it. Each rate is 0.01 to
10,000 requests a second. A request holds the budget back 1/rate seconds, so after a rate
is raised or cleared, the requests sent at the lower one still delay the next by up to
burst/rate seconds, 100 at most. A `burst` needs `declared_rps` or `classes` beside it,
and is at most 100 times the lowest of those rates: 1 at 0.01 a second, 50 at 0.5 (both
refused with `reason` `rate_budget`). An update sends it with
no other change (`reason` `rate_alone`); `{}` clears it, and a value the source already
holds writes nothing. Setting it needs admin on
the namespace: a writer is refused 403 `AUTH_INSUFFICIENT` with "rate_budget is set by a
namespace administrator". A connected source's rate paces its owner's account connection,
which their sources in every namespace and their live searches share, so only its owner
sets it; another admin is refused `CONNECTION_UNAVAILABLE`, as for the source's other
owner-only changes. A crawl source takes none, since its fetches follow its crawl
options. A source assigned to a worker subject takes it alone or beside `paused`, as
`declared_rps` and `burst`, with `classes` naming only `default`; it is kept in the
source's sync state, outside the assignment, and inspect shows it, and its worker paces
its reader's steps to it: each turn holds a share of the worker connection's budget,
which its exchanges renew ([turns](#turns)).

The op stores `rate_budget` whole, so a call that sends `declared_rps` alone drops a stored
`burst` and `classes`. `loom knowledge source update` reads the stored rate through
inspect first and changes only what its flags name: `--declared-rps` and `--burst` replace
their own value and keep the rest, and each `--class-rps` sets its class and keeps the
other classes. `--no-rate-budget` clears the rate, its burst and every class rate; to drop
one class rate or the burst, clear the rate, then declare again what stays. When inspect
shows the caller no `rate_budget`, the command sends nothing.

A namespace admin reads each source's budget as `rate` on `knowledge.source.list`,
`knowledge.source.inspect` (with the stored `rate_budget`) and `knowledge.catalog`. A
connected source's budget is its owner's account connection's, drawn by their sources in
every namespace and by their live searches: only an admin who owns the source reads it
and its `rate_budget`, on the list and inspect, and no card carries it. Another admin
reads neither, and its Rate column reads "—":

| Field              | Meaning                                                                                                     |
| ------------------ | ----------------------------------------------------------------------------------------------------------- |
| `state`            | `paused`, `throttled` (a rate limit in the last 24 hours), `ok`, or `unknown` before the first request      |
| `declared_rps`     | the declared rate, an admin's or the upstream's documented one, the lowest over the source's method classes |
| `learned_rps`      | the rate learned from the upstream's rate limits; null for none                                             |
| `rate_rps`         | the rate the budget lets out now                                                                            |
| `paused_until`     | when the budget lets the next request out, to the second; empty when not paused                             |
| `rate_limited_24h` | rate-limit answers in the last 24 hours                                                                     |

`paused_until` is the instant the source's sync status names for a turn that ended
`rate_limited`, so the Library row, the card and the status read the same time. In the
dashboard the Sources table shows a namespace admin a Rate column: "Paused until" with
that time, "Throttled · 2 in 24 h", the learned or declared rate such as "0.83 req/s",
or the current rate marked "(not declared)", with a tip that names the limit. Anyone
else reads no `rate` and causes no budget read. When the budget store does not answer,
`rate` is left out of a list entry and of inspect, a card's `rate` is null, and the
answer notes `rate_unread`.

### Unfurling links to allowlisted hosts

An item often says little more than a link: a ticket that points at a design page, a
message that names a runbook. A namespace admin can have a source quote the pages its
items link to, from hosts the admin lists. When the source writes an item, Loom reads
the http(s) links in its text, in order, fetches the page each listed link points to and
appends its text after the item's own, as a Markdown block quote under a header line that
names the link and when it was read:

```text
> Unfurled from https://docs.example.com/runbooks/restart at 2026-01-14T09:30:00Z
>
> Restart the queue workers one zone at a time ...
```

The option applies to a source Loom syncs into its namespace and to a source assigned to a
worker subject, whatever its access; a mirrored source Loom syncs, a connected source and a
source worker's registration answer 422 `not_governable`. It is set alone, by a namespace
admin: in the dashboard, the source's details show every reader an **Unfurl links** row
with the hosts, the limits in force and the last sync's counts, and its **Edit…** opens
the option as stored; or from the command line:

```bash
loom knowledge source update --namespace team-docs --name tickets \
  --unfurl-host docs.example.com --unfurl-host wiki.example.com --unfurl-per-item 2
loom knowledge source update --namespace team-docs --name tickets --unfurl-max-chars 5000
loom knowledge source update --namespace team-docs --name tickets --no-unfurl
```

`unfurl` holds `hosts`, exact host names or IP literals with no scheme, port, path or
wildcard, each once (`invalid_host` and `duplicate_host` otherwise, with `field` naming the
host); `per_item`, the links quoted per item; `timeout_s`, the seconds one item's fetches
may take together; `max_chars`, the characters kept per page; and `key_patterns`, RE2
patterns of links that carry a key. A null limit takes the deployment's setting
(`LOOM_KNOWLEDGE_UNFURL_LINKS_PER_ITEM_MAX`, `LOOM_KNOWLEDGE_UNFURL_TIMEOUT_S`,
`LOOM_KNOWLEDGE_UNFURL_MAX_CHARS`), and a value above the setting is refused with
`out_of_range`; a setting lowered later binds every source at once. An update replaces the
whole option, so the command line reads the stored one first and changes only what its
flags name; `hosts: []` turns it off.

The outbound host allowlist bounds the hosts only under `outbound_hosts_mode=enforce`:
then each host must be on it (`host_not_allowlisted` otherwise), and a link to a host it
stops admitting is not fetched. Under `off`, the default, or `report`, the source's own
list alone decides which hosts are fetched from. A host on a private address is reached
only when `LOOM_KNOWLEDGE_UNFURL_PRIVATE_HOSTS` lists it, in every mode.

What is fetched:

- A link that may carry a key is never requested and counts `capability_url`: one with
  user information, a fragment that is not a plain anchor, a query parameter whose name
  holds a key word (`token`, `key`, `sig`, `session`, `auth` and the like), a match of
  one of the source's key patterns, or a value the secret screen would mask, whatever the
  source's secret policy lets through.
- A link to a host the source does not list, or that the outbound host allowlist refuses
  under `enforce`, counts `not_allowlisted`, and so does an `http` link: pages are read
  over https, except from a host `LOOM_KNOWLEDGE_UNFURL_PRIVATE_HOSTS` lists. A link past
  the per-item limit counts `over_limit`. A link in a passage no read serves is left
  alone: one the item's file hides, a comment, or an element its markup hides.
- The rest are fetched side by side under the item's timeout, from the address the host
  resolved to when checked, with no cookie, credential or identity, following no
  redirect. A text, Markdown or HTML page is quoted (an HTML page without the passages it
  hides, read within the same timeout); a redirect, another status or media type, an empty
  page or one not read in time counts `failed`, and so does a host that does not answer.
  After two unanswered fetches in a row a host is skipped for that source for ten minutes,
  and a sync turn waits at most a minute in all on hosts that do not answer: the links it
  skips count `failed` and are tried at the item's next change.

The quoted text is the page's, not the item's: its chunks are stored as `source_class:
external`, with the page's URL and read time in their metadata, and a link found in it is
at most a lead. `knowledge.get` answers `unfurled`, each section's URL, read time and
range in `content`, and the links not quoted by outcome; a sync turn records its counts
in the source's `sync.unfurl`. The secret screen reads the quoted text after the item's
own, and masks a value it finds there even under a `refuse` policy: the page is text the
item's author did not write, so it keeps no item out, while a value in the item's own text
is refused as before. A file stored with its original keeps it when the screen changes
only the quoted text, since the original holds the item alone, and a hidden-text recheck
(`loom docs recheck-hidden`) compares the original with the item's own text and keeps the
quoted pages as they are. A person erasure's
keep-out reads each page as fetched: a page that writes a form of a person an erasure
erased the document for is not quoted and counts `failed`, and the item is written
without it, as its own text allows.

Changing the option leaves stored quotes in place until the source rewrites the item.
A sync that skips an unchanged item makes no page requests. If the source sends a new
revision with the same text and tags, a single upload can keep the existing chunks and
quotes. A batch rewrites the item and fetches its links under the current option.
With the option off, or its link gone, the rewritten item has no quote from that link.
In `knowledge.search`, set `collapse_sections` to `false` to see both the item and quotes
under the same heading. Only the imported item carries `synced_from`.

An edit of the copy keeps
a quoted page while the copy still names it, by a link in the item's own text or by the
page's block still in place under its header line: an edit that drops the link alone
keeps the page, and one that removes the block, or both its header and the link, drops
it. A speaker erasure or a retention cut that removes the only turn linking a page
removes the page and its URL with the turn.

### Source cards

A namespace admin describes a source for the people and agents who choose where to look:
what it holds, what its dates mean and where it stops. The card holds that description,
the admin's tags, descriptions and tags of single items, an authority grade, and example
questions the source answers, which Loom runs to check the card still holds
([card examples](#card-examples-and-field-checks)).

| Field               | Bound                                                                 | Clearing                 |
| ------------------- | --------------------------------------------------------------------- | ------------------------ |
| `description`       | 500 characters                                                        | `''` clears it           |
| `tags`              | 8 tags, each `<prefix>:<value>`                                       | `[]` clears them         |
| `item_descriptions` | 300 characters each, by item key such as `channel:<id>`               | `''` removes one item's  |
| `item_tags`         | 8 tags each, by item key; only `channel:` and `team:` items take tags | `[]` removes one item's  |
| `authority`         | `primary`, `authoritative`, `corroborating` or `unrated`              | `unrated` is the default |
| `examples`          | 5 examples, each a question with its tags and fields                  | `[]` clears them         |
| `archived_on`       | a date ([archived sources](#archived-sources))                        | `''` clears it           |
| `preferred_sources` | 8 sources, each `name` or `namespace/name`                            | `[]` clears them         |

A card holds at most 2,100 item descriptions and 2,100 tagged items. An item key is
`<type>:<id>`: the type 1-31 of `a-z`, `0-9`, `_` and `-`, starting with a letter, and an
id with no space, no control character and no character that renders as nothing. A field
left out, or sent as null, keeps what is stored, and an item map changes only the keys it
names.

- `knowledge.source.update` sets the card of a source of any kind. The card fields go in
  a call of their own: one sent beside another change answers `BAD_CONFIG` with
  `reason` `card_alone`. A namespace admin sets them; a source owner who holds only
  writer does not. The answer carries the card, and the items, `include`, `config` and
  `recording_links` of a shared source; for a connected, crawl or worker source, whose
  details are its owner's, operator's or worker's, those stay empty.
- `knowledge.source.add` of a shared source can start with a card. A connected or crawl
  add answers `card_after_add`: set its card with `knowledge.source.update` once it is
  added.
- `code.repo.set_documents` sets the description, tags and item descriptions of a
  repository's document set, by item key `path:<directory>`, and answers the stored card
  on every call. A repository set takes no grade. Each call restates the documents
  option: `enabled` is required, and `paths` and `link_template` replace the stored
  values, so a call that changes only the card sends them as stored. The card's links
  are checked against the call's `link_template`.
- `knowledge.source.list` and `knowledge.source.inspect` answer each source's `card`:
  the description, the tags and the grade to every reader, and to a namespace admin the
  description's findings in `card_lint`. `inspect` adds the item maps and their findings
  for a namespace admin only. When the cards cannot be read, `card` is null and
  `degraded` names `cards_unread`.
- Every copy of the source carries the card's tags, and a copy of a tagged item its item
  tags, beside the tags Loom writes itself, so `knowledge.search` and `knowledge.list`
  filter on them (`tags`). A card edit reaches the copies already stored within the next
  governance passes, and a mirrored source's copies at its next sync turns, with no text
  written and nothing embedded again; a repository set's card reaches its documents the
  same way as a source's. A tag a worker gave a copy itself stays when the card drops
  it. Until the edit has reached every copy, `card.tags_pending` is true in `list` and
  `inspect` for a source shown to every reader of its namespace (null for a mirrored
  source, and with `degraded` naming `tags_pending_unread` when its state could not be
  read), and `loom knowledge source list` prints `tags pending` for it. An edit that
  changes no tag, such as a new description, also sets it until a governance pass has
  checked the copies again.
- Removing a source blanks its card, and erasing a namespace deletes its cards.

```bash
loom knowledge source update --namespace support --name help-center \
  --description "Holds the help center's published articles. Dates are when an article was last edited. Drafts are not included." \
  --tag team:support --tag lang:en --authority authoritative
loom knowledge source update --namespace support --name help-center --add-tag topic:billing
loom knowledge source update --namespace support --name team-chat \
  --item-description "channel:C0123=Holds the on-call handoffs since 2025." --item-tag channel:C0123=team:oncall
```

`--tag` replaces the stored tags, `--add-tag` and `--remove-tag` change them, and
`--clear-tags` removes them all; the command prints the tags the card holds after the
write, each advisory finding, and each stored text the card now hides. `--example-json`
sets the examples, one per flag, replacing the stored list, and `--clear-examples`
removes them.

#### What the grades mean

| Grade           | Meaning                                                        |
| --------------- | -------------------------------------------------------------- |
| `primary`       | The record itself: where the facts it holds are first written. |
| `authoritative` | Kept by the people who own the subject, and current.           |
| `corroborating` | Useful beside another source, but not to be relied on alone.   |
| `unrated`       | No grade set.                                                  |

#### Tags

A tag is `<prefix>:<value>`: the prefix 1-31 characters of `a-z`, `0-9`, `.`, `_` and
`-`, starting with a letter or a digit, and the value 1-100 characters with no space,
comma, control character or character that renders as nothing. Loom writes some prefixes
on a source's copies itself, so an admin never sets them: `source:`, `source-kind:`,
`source-id:`, `repo:`, `repository:`, `label:`, `state:`, `channel:`, `path:`, `author:`,
`created:`, and any prefix that starts with `prop-` (a page property's facet). Tags are
kept distinct, in the order given.

Of these, a native source's copies carry `created:<YYYY-MM>`, the month its item was
created; `author:<name>` on the item types its `author_tags` option covers; on a Slack
copy, `channel:<name>`, the channel's name lower-cased with spaces and commas left out,
which a rename changes on every copy; and on a source shown to every reader of its
namespace, its `repo:<id>` when it has one.

#### The card lint

A write is linted before anything is stored. A refusing finding answers
`VALIDATION_FAILED` and writes nothing; `detail.findings` names every refusing finding,
each with its rule, field and the matched word, phrase, prefix or host, and
`detail.reason` is `reserved_prefix` or `tag_syntax` for a tag and `description_lint` for
a text. Item tags on an item whose copies carry no item key answer `item_not_taggable`,
and a card past 2,100 items `too_many_items`. The bounds of the table above (more than 8
tags, a text over its bound, an item key of another shape) are the input model's
refusals: `VALIDATION_FAILED` with no `detail.reason`, before the lint runs.

| Rule              | Refuses                                                                                                    | Example                                   |
| ----------------- | ---------------------------------------------------------------------------------------------------------- | ----------------------------------------- |
| `too_long`        | A stored text over its bound, at a read.                                                                   | A 501-character description               |
| `control_chars`   | A character that hides or reorders text, a zero-width one, or a control character other than a line break. | A zero-width space                        |
| `registry_name`   | A dotted word that names a Loom operation.                                                                 | `knowledge.search`                        |
| `loom_word`       | A word that starts with `loom_`.                                                                           | `loom_recall`                             |
| `foreign_url`     | A link to a host the source does not read.                                                                 | `https://example.com/` on a Notion source |
| `agent_phrase`    | A phrase of `catalog_lint_agent_phrases`.                                                                  | "Agents must cite this source"            |
| `tag_syntax`      | A tag not of the form `<prefix>:<value>`, or with a control character or one that renders as nothing.      | `Team Support`                            |
| `reserved_prefix` | A tag of a prefix Loom writes itself.                                                                      | `source:help-center`                      |

A text keeps the joiners, directional marks, soft hyphen and variation selectors that
Persian, Indic, Arabic and Hebrew text and most emoji hold. The other rules read the text
without them and without the other characters that render as nothing (the combining
grapheme joiner and the Hangul fillers), so one inside a word hides no phrase or name. A
link's backslash reads as the slash a browser reads it as.

A card may link to an allowed host or a subdomain of one. The allowed hosts are the
kind's own for a native source (Google Drive and Docs for `gdrive`, `notion.so` and the
sites under `notion.site` for `notion`, `linear.app` for `linear`, the workspaces under
`slack.com` for `slack`); for a worker source whose copies stay in the namespace, the
hosts its copies' links name, asked only for the hosts the card's texts link to; and
none for a worker source whose copies are mirrored. A repository set's card may link to
its remote's host and its link template's host.

`catalog_lint_agent_phrases` is a live setting: comma-separated phrases matched without
regard to case, at most 100, each 1-80 characters. In a phrase, `<op>` and `<tool>`
stand for an operation name or a `loom_` word, so `call <op>` refuses "call
knowledge.search" and leaves "call the support desk". The default is `you must`,
`agents must`, `ignore previous`, `call <op>` and `run <tool>`.

The lint also advises, and an advisory finding stores the text as it is and comes back in
`card_lint`:

| Rule                   | Advises when                                                                |
| ---------------------- | --------------------------------------------------------------------------- |
| `imperative`           | The text opens by telling its reader what to do ("Use", "Never", "Always"). |
| `missing_holds`        | It does not say what the source holds ("holds", "contains", "covers").      |
| `missing_date_meaning` | It does not say what its dates mean ("updated", "created", "sent").         |
| `missing_limits`       | It does not say where the source stops ("only", "not", "since", "until").   |

The last three are English heuristics: they run on a text of at least 8 words that holds
a common English word such as "the" or "and", so a card in another language gets no such
advice.

A stored text is linted again at every read, with the phrases and the operation names in
force then, and without the link check: a description that a phrase added later, or a new
operation's name, now catches is left out of the card (`description` is null, and an item
description is left out of its map) and named to a namespace admin in `card_lint` until
the admin rewrites it. A list reads no item map, so it names a caught description alone;
`inspect` and a card write name caught item descriptions too.

#### Card examples and field checks

A card holds up to 5 `examples`, each a question the source answers: a `query` of at most
200 characters, up to 4 `tags` the search keeps to, and up to 8 `fields`, the tag prefixes
the answer relies on, such as `severity` or `state`. An example's tags count as fields it
relies on too. `knowledge.source.update` with `examples` replaces the stored list. A query
takes the lint's refusing rules and no advice. An example's tag takes the tag syntax; a
prefix Loom writes on copies is allowed, since examples filter by such facets, except
`source:`, `source-kind:`, `source-id:`, `repo:` and `repository:`, which name no field of
the source. `knowledge.source.list` and `.inspect` answer the examples beside the
description, and leave out one whose query the lint now catches, as they do a caught
description.

Loom runs the examples the card shows, each as a plain reader of the source's namespace,
a viewer in no group, over the source's own copies: a search for the query, kept to the
example's tags, with no reranker. The examples run when an update changes them, without
holding up its answer; daily from the governance worker's catalogue leg; and after a
complete listing of a source whose card they flag. An example finds something when a hit
answers it: one as close to the query as the search's noise threshold, or an exact-key
match. One that finds nothing, however near its nearest copy ranks, is `no_hit` and flags
the card. One the probe could not run within 20 seconds or during an embedder outage, or
whose search found nothing while it noted a part it could not read, is `unknown` and flags
nothing. A mirrored source's examples find only what any reader of the namespace finds,
so an example that only a private item answers is `no_hit`, and the card says so to any
reader without naming the item. A restricted namespace admits a reader only through a
grant of its own, and a collection only through grants; the probe holds none, so there
each example is `unknown`, except in a collection that grants everyone in the org at
least `viewer`.

When a full listing of a source shown to every reader of its namespace completes, Loom
reads the fields its copies carry, the copies that listing left, without holding up the
listing. A field an example relies on that none of them carries is missing and flags the
card. An incremental turn reads only what changed, so it changes no verdict, and a field
only a few copies carry is not missing. A `github` source lists each repository whole at
its own times, so its fields are read after a turn that ends one of those listings, once
every repository has had one. A mirrored source's fields are not read, since they would
come from its mirror.

`knowledge.catalog` with the `probe` part answers the card's `examples`, the last run in
`probe` (`ran_at`, `failing`, `hit_at_1`, and each example's `outcome`, `card_rank` and
`reason`: why it failed, or the error's kind, or `partial`, when it is `unknown`; see
[example questions](#example-questions)) and `missing_fields`. `probe` holds only a
run of the examples the card shows: after an update changes them, or the lint leaves one
out, it is null until they run again. A flagged card is an `ops.incidents` incident of
kind `source_contract` with reason `card_probe_failing`, its detail such as "1 of 3
examples failed; fields missing: severity", until a probe passes. The gauge
`loom.catalog.cards_probe_failing` counts such sources
([`LoomCatalogCardProbeFailing`](../operations/alerts.md#loomcatalogcardprobefailing)).

```bash
loom knowledge source update --namespace support --name tickets \
  --example-json '{"query": "open incidents this week", "tags": ["state:open"], "fields": ["severity"]}'
```

#### Example questions

An example may also name the read that answers its question and what the answer must
show. An agent reads that call on the card as data, and the probe checks it:

- `expected_call`: `op`, one of `search.query`, `knowledge.search`, `knowledge.get` and
  `knowledge.list`, and `arguments`, that op's own arguments (at most 16, 4,096 bytes as
  JSON, and 4 levels of lists and objects in one argument). `query` defaults to the
  example's question where the op takes one. The arguments may not set `org`,
  `namespace`, `namespaces`, `namespace_scope`, `glossary_namespaces`, `agent`,
  `user_id`, `session_id`, `session_ids`, `run_id`, `include_scoped` or
  `include_hidden`: the probe reads the card's namespace alone, as a plain reader.
  Arguments the op does not take, or values it refuses, answer 422 `BAD_CONFIG` with
  `reason` `example_call_arguments` and `field`, naming the first problem and not the
  value, and nothing is stored. So does a `knowledge.get` of the address of a card the
  probe's reader is shown, or an item of the card's namespace at one, beside a field a
  card refuses ([catalogue hits](#catalogue-hits)): the update looks that card up as the
  probe's reader, under the namespace's sources lease. A look-up that cannot tell whether
  that reader is shown the card, as when the reach of a composite card's namespace cannot
  be verified, answers 503 `BACKEND_UNAVAILABLE` with `reason` `card_shown_unverified`,
  and nothing is stored: resend the update. Every string of the arguments, at most 300
  characters, takes the lint's refusing rules, as the question does.
- `expected_property`: `min_hits` (1 to 50, default 1), the hits the answer must hold;
  `from_source` (default true), to count only hits from this source; and `contains`, at
  most 200 characters that one counted hit must hold, in any case. The hits of a
  `search.query` answer are its `knowledge` section's, of `knowledge.get` the document
  it found, and of `knowledge.list` its rows, read with their tags, title and preview
  whatever `fields` the call names. `contains` reads a hit's title and content, and a
  list row's title and preview, which holds only the start of its text. A hit of
  `search.query` or `knowledge.search` counts only when it answers the question, as for
  an example with no expected call, whatever similarity floor the arguments set. A
  search by words alone (`search_mode: "lexical"`) or ordered by date holds only hits
  that share the question's words, and each of them counts.

An example with no `expected_call` runs the search described above, asking for
`min_hits` hits when that is more than 5. A failing example's `reason` says why:
`min_hits` (fewer hits than asked, none included), `from_source`, `contains`, or
`call_refused:<CODE>` for a read refused with a 4xx other than 429, `<CODE>` being the
error's code (`VALIDATION_FAILED` for a value the op refuses). A read refused with a 429
or a 5xx, or one past 20 seconds, is `unknown` and flags nothing, as is an example whose
call sets an argument the op does not take (`unknown_argument`), which a later
release's op may take.

Before each example's read, the probe searches the catalogue for the question
(`search.query` with `sections: ["catalog"]`, the first 10 hits, as the same plain
reader) and records the card's place in `card_rank`: 1 for first, 0 past the tenth, null
when that search did not rank every card, because it failed or, with the embedder down,
served only the cards the question names. The source's own hit and its items' hits both
count as the card. `probe.hit_at_1` is the share of the ranked examples whose card ranked
first; a rank never flags a card. The card's `catalog://` text lists each example's call
and property under its question, then each example's outcome, reason and rank, and a
line such as "Hit@1 on the examples: 3 of 5". The probe keeps outcomes, reasons and
ranks, never what a read answered.

```bash
loom knowledge source update --namespace support --name tickets \
  --example-json '{"query": "refunds for annual plans", "expected_call": {"op": "knowledge.search", "arguments": {"top_k": 3}}, "expected_property": {"contains": "annual"}}'
```

During a rolling upgrade, a replica of an earlier release that runs examples refuses an
update whose example carries `expected_call` or `expected_property` with 422 and stores
nothing, and runs such a stored example as a search for its question. Edit these
examples once every replica runs this release.

### Catalogue

`knowledge.catalog` answers each active source of the namespaces a caller reads as one
card: what it holds and how far to rely on it (its [card](#source-cards)), its items, how
it is read and how current it is, and then the namespaces' document sets. An agent reads
it to choose where to search.

- `namespace`, and up to 20 more `namespaces`: one the caller cannot read is left out
  and named nowhere, as one that does not exist. `sources` and `kinds` keep only the
  sources named. `fields` fills only the optional parts it lists (`items`, `mode`,
  `capabilities`, `clocks`, `data_sets`, `contract`, `card_lint`, `probe`, `rate`,
  `cost_30d`, `mode_advice`, `progress`, and parts later releases fill), and a part left
  out is not read. With no `fields` a card fills every part but `contract`, which repeats
  its mode, words and data sets, and `progress`, which reads each namespace's pass
  records.
  `include_items: false` lists no items.
  `lint` adds the stored card's findings for a namespace admin; from anyone else it is
  named in `ignored_args`.
- Each card names the source, its namespace and kind, its `engine` (`native` or
  `worker`), what kind of `owner` its copies have (`namespace`, `person` or `worker`,
  never who), its `state` as a read's coverage names it (or `failed` for a live source
  whose operation failed its [probe](live-queries.md#probes) three times in a row), the
  card's `description`,
  `tags` and `authority`, the copies the caller may read (`documents`), the tag prefixes
  its copies carry (`facet_prefixes`, which `tags` filters on), its `mode` (the rung of
  its lowest data set) and `quality_tier`, each capability word's state, its data sets,
  its `clocks`, its items and, when `fields` names it, its
  [`contract`](#a-sources-contract), from which the mode, words and data sets are read.
  Nothing of a source's configuration or credential is in it. A namespace admin's card
  also holds the source's `rate`, its [upstream budget](#a-sources-upstream-rate) as the
  Library row shows it, except a connected source's, and `cost_30d`, its spend over the
  last 30 days (`window_days`) in dollars: `embedding_usd`, the embedding spend, and
  `extraction_usd`, the model calls' share, each summed from the
  [ledger rows booked to the source](observability/cost-and-usage.md#spend-per-source).
  `includes_mirrors` is false when a mirrored source's spend on its copies is left out:
  those rows follow items a namespace admin may not be admitted to, so only a platform
  admin's figure counts them. Anyone else's card holds null for both, as does a card
  whose budget store or ledger did not answer; the answer's `degraded` list then names
  `rate_unread` or `cost_unread`. A word's `reason`, why it is unproven, is shown to a
  namespace admin and is `''` for any other reader.
- `mode_advice` holds the moves of a data set's mode that its reads, live legs and spend
  over a window advise, computed once a day
  ([mode advice](../architecture/source-contract.md#mode-advice)), with `computed_at` the
  time those figures were read: each move's
  `data_set`, its rung now (`current`), the rung advised (`to`) and its `reasons` as
  codes. A namespace admin applies a move with `knowledge.source.update`, sending `to`
  unchanged as the data set's `modes` value, or, on a rolling Drive source, which refuses
  `modes`, sending `to.days` as `kind_options.rolling_days`
  ([the admin's choice](../architecture/source-contract.md#the-admins-choice)). Either
  call clears the move, and nothing moves a mode on its own. Only a namespace or platform
  admin reads a move's figures (`signals`, which include spend), and `applicable` is true
  for a caller who may set the mode. It is null when no move applies now.
- An item answers its key, name, follow state, confirmation, listing state, description
  and tags, its copies' count and date range, and `content_state` (`behind` past the
  content bound). A chat channel's `tags` end with the `channel:<name>` facet its copies
  carry, so a search can be kept to the channel the card lists.
  Copies are counted per item only where a copy's address names its item, as a chat
  channel's does; another item, such as a folder, answers its count and dates as null,
  and its copies count toward its source's `documents` alone.
- A channel a follow item matched that waits for its notice is in the card's
  `pending_notice`, never among its items, with `pending_since`, when it began to wait,
  and `age_s`. A waiting channel of a source shown to every reader of its namespace shows
  to each of them, unless the source reads private channels; one of a mirrored source,
  or of a source that reads private channels (`private`), shows to a platform admin, and
  to a namespace admin only where it is shown the source's items by name (below).
  It leaves the list at the first catalogue refresh after its notice is confirmed.
- A follow-mode chat source lists its own channel items and the followed channels a
  description names, and counts every channel it follows that the reader may see, listed
  or not, in one `summary` line, such as `support/chat: follows 500 channels`; a waiting
  channel is not counted. A request whose `sources` names that source alone lists each
  channel it follows, waiting ones aside, as an item instead, with no line, which is how
  to learn a channel's `key` to describe it. With `include_items: false`, each source's
  items are counted in one line, such as `support/handbook: 12 items, 340 documents`.
- With no `sources`, the answer also lists each namespace's document sets, counted over
  the documents every reader of the namespace may read (no access list, no user). They
  are counts, read with the items' counts, so a `fields` without `items` lists none:
  - `repository_sets`: one card (`type` `repository_set`, `kind` `repository`) for each
    repository whose documents `code.repo.set_documents` writes into the namespace,
    named by its `repo:<id>` tag, with its `documents` and its card's description and
    tags. `kinds` keeps them when it names `repository`.
  - `pushed_sets`: the 20 tags with the most documents among those no source and no
    repository wrote, a tag Loom writes itself (such as `source:`) aside, each with its
    `documents` and the date of its newest document (`newest_at`), a document's ingest
    time standing for the date it does not record. `kinds` leaves them out.

  A namespace's sets are counted in the background, at most once every 15 minutes, two
  namespaces at a time on each replica, and a read never waits for a count. Until the
  first count is kept, `coverage` names the `catalog` leg `partial` with the reason
  `sets_pending`; when the sets could not be read, or their count failed before any count
  was kept, with `sets_unread`. A failed count leaves the sets of the last count served,
  unless it could not even read which count stands, when the namespace reads
  `sets_unread`; the next count runs 15 minutes later.

An answer is a list of entries in one order: the cards (per namespace, the sources by
name, then registrations, then repository sets), the waiting channels (the longest
waiting first), the described items, the other items (each the most documents first),
the summary lines, and the pushed sets (per namespace, the most documents first). A page
holds at most 5,000 entries and, under a reply budget (`reply_chars`, or an MCP
connection's), the entries that fit, each measured as dumped with a live operation's
`example` as the connection calls it (through `loom_op` it is longer than its dump);
over HTTP with no `reply_chars` it is the whole answer up to 5,000 entries. A cut page
is `truncated`: `cut` names why (`reply_budget`, `transport_ceiling`, or `cap` at 5,000
entries) and how many entries remain, and `next`, the same call as `cut.next`, reads on
with the request's own fields, the `audience` the request named by its field, the
`X-Loom-Audience` header or its token, and a `cursor`. A page takes the entries after
the cursor in order and stops at the first that does not fit, so following `next` to the
end serves each entry once while no page says `set_changed` (below). An entry too long
for a cursor to name, such as a pushed set whose tag runs to thousands of characters, is
left out of every answer. An item or waiting channel whose card the page does not serve
brings the card's header: its `type`, `namespace`, `name`, `kind`, `engine`, `owner` and
`state`, every other field left at its default, and `continued: true`, so a client adds
the entries to the card an earlier page served. Every page reads the counts its first
page read, so the order holds while the catalogue refreshes, and serves of them only
what the newest refresh still holds: an item, a document set, or the copies under an
access list, gone since, is left out, so a later page shows nothing a new read would
hide. A page whose entries differ from the first page's, such as after a source was
added or an entry was left out this way, or after a card's description, tags, authority,
examples, archive date or replacements or an item's description or tags changed, says
`set_changed: true`. It still takes the entries after the cursor, placed as they read
now, and a card row keeps no earlier version: an item whose description was added or
removed since moves between the described and the other items, so that chain may serve
it a second time or not at all. A client that needs every entry exactly once starts
again without the cursor when a page says `set_changed`. A cursor is bound to its
request, its caller and the audience it was read for: sent with other filters, by
another caller, or for another audience or none, it is refused `CURSOR_FILTERS_CHANGED`.
One the server did not make, or one whose first page read the catalogue more than an
hour before its newest refresh, is refused `CURSOR_INVALID`: start again without it. A
budget too small for the first entry is refused with `reply_budget_too_small`, which
names `sources`, `kinds`, `fields` and `include_items` to narrow by; sent back as
`reply_chars`, its `min_reply_chars` serves the first page.

An item of a source shown to every reader of its namespace shows in full to each of them.
An item of a mirrored source shows as its copies' access lists allow:

| Reader                                   | What it sees of the item                                    |
| ---------------------------------------- | ----------------------------------------------------------- |
| One a copy's access list admits          | the item, counted from the copies that reader may read      |
| A platform admin                         | the item, every copy counted                                |
| A namespace admin the lists do not admit | its name, confirmation, follow state and listing state      |
| Anyone else                              | nothing: the item is not listed, nor counted in `documents` |

A reader is admitted to a mirrored item through the copies counted under it, so an item
whose copies no address names, such as a folder, admits no reader: it shows in full to a
platform admin and by name to a namespace admin, and to nobody else, while the copies a
reader may read still count toward the source's `documents`. A namespace admin's view by
name holds codes of the source's listing, so for a connected source, whose codes are its
owner's, and for a worker's source, a namespace admin sees what any reader sees. So does
every caller on a deployment that does not require sign-in.

| Clock             | Its evidence                                                              | Past its bound                                                                                  |
| ----------------- | ------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `content`         | the last complete turn, else the last sync; a worker's last verified turn | `behind`, after `knowledge_source_age_objective_factor` sync intervals (3 by default)           |
| `permissions`     | a mirrored source's last complete access listing                          | `withheld`, after `knowledge_source_acl_stale_seconds`: its copies are served to no one         |
| `discoverability` | none yet                                                                  | `not_applicable`                                                                                |
| `deletion`        | the last complete listing; a worker's last verified turn                  | `behind`, or `withheld` for mirrored and worker copies, which are held back by their own bounds |

The deletion bound is `knowledge_source_deletion_lag_max_seconds` (3 days by default), or
a worker source's copy withhold bound when that is lower. A source shown to every reader
of its namespace, not a worker's, with no complete listing within twice its deletion bound
is an `ops.incidents` incident of kind `source_contract` with reason `deletion_lag`; a new
source is judged from when it was added. A mirrored source's clocks go to its admins as
codes, with their times to a platform admin alone; anyone else sees its content clock,
from the last sync its entry shows.

The counts and clocks come from the governance worker's catalogue leg, which refreshes a
source shown to every reader of its namespace every 15 minutes, and a mirrored source at
the end of its sync turn, in its mirror: a read counts nothing. A read judges each clock's
state, and each item's content and listing state, from the times and bounds the last
refresh kept, so no state outlives the refresh that wrote it. A source's copies are
counted again when they changed since the last count, and at least once a day. A source
whose copies fall into more than 20,000 item and access-list groups shows no count. When
part of a namespace could not be read, `coverage` names the `catalog` leg `partial` with
the namespaces concerned and the most telling reason: `reach_unverified` when a mirror's
access evidence could not be read and its items are left out, `sources_unread` when the
sources' states or catalogue rows could not be read, `cards_unread` when their cards could
not be read and the cards answer without a description or tags, and `hits` when the
catalogue rows passed the bound one read returns and the sources it may have cut answer no
item and no count.

#### The catalogue from the command line

`loom sources catalog --namespace eng` prints one line a card: its namespace and name, its
kind and type, the mode it is read at, its state and the documents you may read, then the
first sentence of its description. A card whose examples failed or whose fields
are no longer provided adds a `probe:` line, and a namespace admin's card its `cost 30d:`
line (with `(mirrored spend left out)` when the mirror's rows are not counted) and its
`rate:` line. The repository sets follow as cards, then one line a pushed set. It reads
every page through `next`, asking only for the card parts it prints and no items.
`--source` and `--kind` keep the sources named, and `--json` prints the answers of the
pages it read as one JSON array, or a refusal's code and detail. With `--json` and one
`--source`, the card lists the items you may see, each followed channel included: an
item's `key` is the KEY that `--item-description` and `--item-tag` of
`loom knowledge source update` take.

```bash
loom sources catalog --namespace support --source team-chat --json
```

In the dashboard, Library → Sources → **Catalogue** shows the same cards to every reader
of the namespace ([document sources](dashboard.md#document-sources)), and a namespace
admin edits a source's card in its **Edit card** dialog.

`loom sources catalog --namespace eng --lint`, from a namespace admin, adds each card's
findings, one line each with its action (`refuse` or `advise`), rule, field and the matched
words, then the number of cards and findings, and exits 1 when a card holds a refusing
finding. From anyone else, or from a server that sends no findings, the server ignores
`lint`; the command says so and exits 1.

#### Catalogue hits

`search.query` (over MCP, `loom_search`) answers a `catalog` section beside its other
sections: the cards a question names or means, best first, at most `top_k`. Each source's
card has an index line of at most 300 characters: its name, kind, mode, quality tier and
the first sentence of its description. Up to 200 items of each source shown to every
reader of its namespace have one too, the described items first and then by name: the
source's and the item's names, the kind and the first sentence of the item's description.
A channel waiting for its notice has none, nor has a channel a source follows that no
description names, which a `knowledge.catalog` listing of several sources counts in the
source's summary line: such a channel is no hit, whatever other cards a search reads.
A namespace indexes at most 2,000 lines: every card's own line first, then the lines of
the cards' items and operations, one line of each card in turn, so past the bound each
card loses its last ones. An item of a mirrored source has no line, since its name comes
from the mirror, nor has a channel of a Slack source that reads private channels, which
`knowledge.source.list` and `.inspect` show only to the callers who may see it
([channels per viewer](#channels-per-viewer)); no search finds one by name, and the
source's card lists the items its reader is shown. A line holds no count, so a sync
leaves it as it is. A live source and each of its approved operations have a line too
([find an operation](live-queries.md#find-an-operation)), once every replica runs the
release that adds them.

- A card is a hit when the question names it exactly or when its line's cosine
  similarity to the question reaches `mcp_loom_search_catalog_min_similarity` (0.30 by
  default, changeable at runtime). The whole question names a card whose name or key it
  is (`<source>/<item key>` for an item); one word of a longer question names a source's
  card alone, since an item's name, such as a channel's `general`, is often a plain word.
  The words a line shares with the question only order the hits: exact names first, then
  the reciprocal rank fusion of the similarity and the shared words.
- A hit holds `type`, `name`, `namespace`, `kind`, `description`, `mode`, `state`,
  `source_uri`, `ref`, `matched_by`, `evidence` and `next`. `type` is `source` or `item`,
  `registration` for a live source and `operation` for one of its approved operations
  ([find an operation](live-queries.md#find-an-operation)). `description` is the first
  sentence of the card's or the item's; an item a namespace admin sees by name alone
  carries no description and no mode. An operation's hit also holds `probe_state`, what
  its last golden-parameter probe found, and its `next` calls it through `live.query`,
  for the `audience` the search named when it named one. A card, an item or an
  operation the reader is not shown is no hit, and is counted nowhere. `ref` (`card:`
  and 24 hex digits) is the same for the card on every search,
  and `exclude` takes it. `matched_by` is `key` for a card the question names exactly,
  else `meaning`, with `words` when its line holds a word of the question. `evidence` is
  `discovery`: a hit says where to look, not what is true.
- `source_uri` is the card's address, which `next` reads whole: `knowledge.get`
  (`loom call knowledge.get`; over MCP, `loom_fetch`, where a hit leaves out a `next`
  that reads its own address) with `source_uri` `catalog://<namespace>/<card>`, each
  part percent-encoded, and `namespace`. A card of another type than a source's is
  addressed under its type, such as `catalog://<namespace>/registration/<live source>`,
  so a source and a live source of one name each keep their own. An item's hit reads its
  source's card, and an operation's `source_uri` is its live source's card's address. The
  card comes
  back as Markdown: its description, kind, engine, mode with its ceilings, tier, clocks,
  facets, items, data sets, examples and last probe, as `knowledge.catalog` shows it to
  that reader, and a long card pages by `chars` as a document does. On the address of a
  card the reader is shown, `include_superseded`, `known_as_of`, `revision`, `draft`,
  `draft_id`, `include_turns`, `turns_cursor` and `include_hidden` are refused with 422
  `VALIDATION_FAILED`. An address that names no card the reader is shown (none of that
  name, or one the reader may not see) is read as a document's, and answers
  `found: false` when no document is stored there. `knowledge.add`, `.upsert`,
  `.bulk_add` and `.ingest` store no new document at a `source_uri` that starts with
  `catalog://`: where no live document is, they answer 422 `VALIDATION_FAILED` with
  `detail.reason` `card_address`. A document an earlier release stored at such an address
  is still listed, searched and written (a new revision, a metadata edit, an erasure's
  rewrite), and `knowledge.get` reads it as a document unless its address names a card of
  `namespace` that the reader is shown, as `next` spells it, which reads the card:
  `knowledge.list` with `uri_prefix` `catalog://` finds such documents, and once one is
  written again at another address, `knowledge.delete` removes the old one.
- `exclude` names a hit by its `ref`, which leaves out that hit alone, or a card by the
  `catalog://` address its `next` reads: a search whose `exclude` holds that address
  serves no hit that reads it, so a source's address leaves out its items' hits too. An
  operation's hit reads no card, so only its `ref` leaves it out. An address still counts
  toward `search_exclude_max` and is compared with memory keys as any other ref is.
  `dedupe` and `collapse_documents` fold nothing here, since each line is a distinct
  card.
- The section reads the namespaces the knowledge section reads: under `namespace_scope`
  `all_mine`, the addressed namespace and the caller's namespaces of
  `knowledge_search_fanout_kinds` (memory, collection and personal namespaces by
  default), so a source kept in a collection is a hit of a search addressed to a memory
  namespace; under `this`, the addressed namespace, and for a collection the collections
  inside it the caller reads. It compares 64,000 lines at most: the namespaces that hold
  lines are taken in the fan-out's order, the addressed one first, while their lines fit,
  which 32 full namespaces do. That bound is a trim, so its leg stays `searched` and names
  the namespaces past it (`namespace_bound`), and the answer stays complete. When the
  fan-out itself left namespaces unread, the leg is `partial` (`fanout_limit`), as the
  knowledge leg is, and names those too.
- The section runs on the first page of a search that names no `sections`, or names
  `catalog` among them, and not on a later page. At another time (`known_as_of`,
  `as_of`) it is listed skipped (`not_at_record_time`): a card is read as it is now. It
  runs beside the other sections, so it adds time to an answer only when it is the last
  to finish. `reviewed_only`, a literal filter (`contains`, `match: "all"`,
  `uri_prefix`), `tags`, `exclude_tags`, `since` and `until` skip it (`filtered_out`),
  then a question with no words (`no_query`), then `order: "recent"` (`order_recent`):
  cards are ranked by relevance alone. `sources` and `kinds` keep the selected sources'
  cards and their items, read in the namespaces that hold a selected source.
  `mcp_loom_search_catalog_enabled` (on by default, changeable at
  runtime) turns it off for the deployment: a search that names no `sections` then
  answers no `catalog` section, and one that names `catalog` gets it skipped
  (`not_configured`). When the question cannot be embedded, the section serves
  the cards it names exactly and its leg is `partial`, with the error's code and the
  namespaces its scope left unread.
- A reply budget's cut parks a dropped hit by its card; the page reads the card again as
  the reader is shown it then, and counts one gone or no longer shown in
  `withheld.changed_since_page`. The caller's own reads of a card can lift it among the
  first cards it is shown ([catalogue cards](./unified-search.md#catalogue-cards)): a
  `knowledge.get` of a card's address from its start leaves a `catalog_card` read receipt
  under the card's type and name, and a later page of the read leaves none. A request
  whose receipts would not tell it from another caller's, as the catalogue cards section
  lists, leaves none either. A person's own token, and a bot reading for a person by
  delegation or acting for them, leave one.
- The lines and their vectors are refreshed at once, after any refresh of the namespace
  the governance worker is running, by `knowledge.source.add`, `knowledge.source.remove`
  and a `knowledge.source.update` of a field a line holds (`description`,
  `item_descriptions`) or of the card's contract (`modes`, `lag_bounds`, `terms`); an
  update of `tags`, `item_tags` or `authority` changes no line. A process runs one such
  refresh per namespace: the changes that come while it waits or runs cost one more
  refresh, when it ends. The governance
  worker's passes refresh the rest, the longest ago first (its
  [index lane](../architecture/source-governance.md#card-tags)): a namespace whose last
  refresh failed or ran out of time, one with a source written since that refresh
  started, and one last refreshed an hour ago. So an assignment, a worker's registration
  or commit, a namespace's deactivation and the item lists, modes and tiers a sync
  changes reach the index within that hour. A line is embedded again only when its text,
  the embedding model or the width the model emits changed, and a refresh that fails
  keeps the lines it had. A removed card's line is hidden at once and deleted 30 days
  later. Nothing is indexed until every replica runs the release that adds the index, and
  a namespace erasure deletes the namespace's lines; the lines a deleted namespace still
  holds, as after an erasure by an earlier release, go as a removed card's do when the
  governance worker's index lane next reaches the namespace.
- No tool listing reads the catalogue: adding a source changes no `tools/list` answer,
  and no source's name reaches a tool description.
- During a rolling upgrade a replica of the previous release answers no `catalog`
  section, and its `knowledge.get` of a `catalog://` address answers `found: false`.

### Composite reads

A composite read is a named set of reads a namespace admin declares once, with parameters,
and a person approves before it serves. Each part runs one operation with that
operation's own input and checks:

| Part kind | Runs                                                                                                                                             |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `search`  | `search.query` over one namespace, its request's `namespace`, else the composite's, whatever the op's default scope                              |
| `fetch`   | `knowledge.get` in its request's `namespace`, else the composite's                                                                               |
| `query`   | `knowledge.query`, as `fetch` picks its namespace                                                                                                |
| `live`    | one named operation of `live.query`: its request holds `op` (`<namespace>/<live source>/<operation>`) and only `params`, `fields` and `max_rows` |

A part's request leaves out what each call supplies: `org`, `agent`, `user_id`,
`session_id`, `read_scope`, `audience`, `run_id`, `deadline_ms`, `reply_chars` and
`include_per_item`. Every part reads per-item content as the `live.query` call that runs
it asks (`include_per_item`); a part cannot set its own. A `search` part sets no
`namespaces` and no `namespace_scope` other than `this`, a `fetch` part's `items` name no
`namespace` of their own, and a `live` part never names another composite read.

A binding fills one field of a part's request when the composite runs. `path` is the
field, dotted (`links.depth`), and a `name[]` segment maps a list into objects:
`items[].source_uri` from two addresses gives two items, each with its `source_uri`. A
binding takes `param`, a declared parameter (`string`, `integer`, `number`, `boolean` or
`strings`, each with an optional `default`), or `part`, an earlier part, with `select`:
`addresses` of a `search` or `fetch` part's items, or `column:<name>` of a `query` or
`live` part's rows. A binding never fills `namespace`, `namespace_scope` or `namespaces`,
at any depth (`items[].namespace`), so the person who approves sees the namespace each
part reads, nor a `live` part's field other than `params`, `fields` and `max_rows`. A
binding reads only an earlier part, so the parts run in waves: the ones bound to no part
first, then each part once every part it reads answered.

`knowledge.composite.set` checks each part's request, its bindings filled with
placeholders, against the input of the op it runs. With `dry_run` it answers each part's
check, the waves, the digest and the card lint's findings on the texts the card shows,
and stores nothing. A field a column fills is checked only when the composite runs, where
its value exists; so are the op's own limits, such as `knowledge_fetch_max_items`, and
whether the caller reads a part's namespace. A request key the op's input has no field
for is an error at its place, since a call of the op would run without it: at the top
level `request.<key>`, and inside an object a field reads, such as a `query` part's group
column, `request.group_by.0.column.<key>`. A stored request holds no key its op drops.
That includes the keys a transport reads off a call itself, such as `consumer` and
`traffic_class`: a part runs through no transport, so nothing would read them. When the
keys cannot all be listed (an empty name, one that is not valid UTF-8, or names past
2,048 bytes together), one error at `request` names none of them. The op's input gives
its own error under a key inside a request field, such as for an unknown key of `links`,
which refuses one, or a `live` part's `params` key past 64 characters. Such an error
judges that key alone: an empty name, one past 2,046 bytes as an answer lists it, or one
that holds U+FFFD ends the error's place at its parent, such as `request.links` or
`request.params`, and the message says a key's name is not shown. A sibling key that can
be listed is still named, and each key that cannot gets an error of its own. A key of
`links` that is not valid UTF-8 is refused at `request.links`, and the message, in the
input's own words, does not say a key's name is not shown: the input refuses the field's
keys before it reads any. A `params` key that is not valid UTF-8 reads as U+FFFD in the
input's error, so that error ends at `request.params` and says the name is not shown.
The set's own 422 places its errors by the same rule, such as the error for a part's key
other than `id`, `kind`, `request` and `bindings`
([the error envelope](../reference/errors.md#the-error-envelope-over-http)). Only a set
checks the keys: a list or an approval reads a stored version as it was stored. From the
command line, with the declaration in a file:

```bash
loom call knowledge.composite.set --data @composite.json dry_run=true
loom call knowledge.composite.set --data @composite.json
```

The file holds `name`, `description`, `params` and `parts`. A `namespace` key in it wins
over `--namespace` and the token's namespace; `namespace=<ns>` on the command line wins
over the file.

In the dashboard, a namespace admin adds one from the same file under Library → Sources →
Catalogue → Composite reads → **Add from file**, which refuses a file whose `namespace` is
another than the open one: **Check** sends the dry run and lists each part's check, and
**Save** stores the version. The section lists each approved composite read to every
reader of the namespace, and each pending version to its admins with **Approve** and
**Discard this version**; an approved one has **Remove**.

Without `dry_run` a declaration whose parts all pass is stored as `pending` under its
digest: the hash of its description and its declaration, without the name, so the same
body under two names has one digest. A set of a digest that is pending or approved writes
nothing and answers its state (`stored: false`). A name holds one pending version: a new
one supersedes the version waiting, which stays approvable by its digest. A namespace
holds at most 200 composite reads, counted when a set adds a name or an approval brings
back a name with no pending or approved version (`too_many_composites`), and one declares
at most `knowledge_composite_max_parts` parts (16 by default, at most 64).

Only a person approves a version, over HTTP: in the dashboard, Library → Sources →
Catalogue → **Approve**, which shows the description, the parameters and each part's op,
namespace, request and bindings, and the change from the serving version, then the lint
findings and the digest, before the approve control is enabled; or with
`loom call knowledge.composite.approve name=<name> digest=<digest>`, which asks at the
terminal first. An agent's token and every MCP call are refused with `person_only`: an
agent may declare a composite read through `loom_op`, and it runs under every reader's
authority once approved. Approval runs the card lint on each text the card shows: the
description, each parameter's description and each string of a parameter's default. It
refuses a text that names an operation or a `loom_` word, instructs agents, links to a
host other than this deployment's own `public_base_url` (any link, when it is unset) or
holds a hidden character (`description_lint`, with `field` naming the text, such as
`params.1.description`). The approved version serves; the one approved before it is
superseded, and a pending change leaves the approved version serving until it is
approved itself.

`knowledge.composite.remove` with a pending version's `digest` discards that version and
leaves the serving one; without `digest` it retires the name, its pending version and its
card, and a person who approves one of its superseded versions brings it back.
`knowledge.composite.list` answers the approved versions with their parameters, parts and
the call that runs them, and each text as the card serves it. A namespace admin's answer
also holds each part's request and bindings, the texts as written with their lint
findings and when each version was set, and `include_pending` adds the pending versions.
Another caller's `include_pending` is answered the approved versions alone, and `applied`
names the field.

Each approved composite read is a catalogue card of type `composite`, at
`catalog://<namespace>/composite/<name>`, with its parameter schema, its parts and the
call that runs it, and a line of the catalogue index, so a `loom_search` for its name
finds it. The card's `example` that `knowledge.catalog` returns is one call item (`op`
and `params`), an entry of a `live.query` request's `calls`, and names no audience; the
whole `live.query` request that `knowledge.get` renders for the card carries the
`audience` the read of the card named. Each text is linted again at every read with the
phrases and operation names in force: a description or a parameter's description that a
refusing finding holds is left out, and so is a parameter's default that holds one. The
card and the line serve only to readers of its namespace; a card whose namespace grant
cannot be verified is left out, and the answer says so in `degraded`
(`identity: composite_reach_unverified`). Each version is a row of
`loom.knowledge_composites` that names no person: who set, approved or removed it is in
the audit log, whose rows hold the name and digest only. A namespace erasure deletes
every version, whatever its state (`knowledge_composites.delete`), so a card stops
serving and no digest the audit log keeps can be approved again. Until then, any version
not removed makes the name in use
([what a new name may claim](../architecture/security.md#what-a-new-name-may-claim)),
whether the name is soft-deleted or was never registered: a sign-up or another identity's
first write does not take it over. An approved version serves its card to the name's
readers, a pending one is listed to the next admin through `include_pending`, and a
superseded one can be approved again by its digest, which the audit log keeps.

#### Running a composite read

A reader of the namespace runs the approved version of a composite read with one call of
`live.query` (`loom_query` over MCP), the card's `example`: `op`
`<namespace>/composite/<name>` and its `params`. From the command line:

```bash
loom live query eng/composite/blocker_fixes topic=crash
```

prints a table of the parts (`PART`, `KIND`, `STATUS`, `REASON`, `MS`), then each part
under `== <part> (<kind>) <status>` as a direct call of its op prints: a search's hits, a
fetch's documents and their links, a query's or a live call's rows. `--json` prints the
`live.query` answer as the server sent it.

- **Parameters** bind as a live operation's do. A name the composite does not declare, a
  required one left out or a value not of its type and bounds (the string `"5"` for an
  `integer`) refuses the call `param_invalid` with `rewrite.param`, `rewrite.schema`
  (null for an undeclared name), `rewrite.value` and `rewrite.text`, and no part runs.
  On the command line `n:=5` sends the number 5 and `n=5` the text 5. A parameter left
  out takes its default. A composite call takes `id`, `op` and `params` alone: another
  call field, such as `fields` or `max_rows`, refuses it `param_invalid` naming the
  field, and `estimate_only` refuses it `estimate_unsupported`.
- **A name that does not run**, with no approved version, removed, or in a namespace the
  caller does not read, answers as an operation that does not exist.
- **Waves and the deadline.** The parts run in their waves, the parts of a wave at once,
  at most 8 parts of one request at a time across its calls, all under the request's one
  deadline (`deadline_ms`, else `live_query_deadline_s`): a part's wait for its turn and
  its checks count too. A `live` part's own call is sent what is left of it less 100 ms,
  so the part answers `cut_off` before the request's timer stops it. A call whose
  composite could not be read before the deadline answers `cut_off`/`deadline` and names
  nothing.
- **Each part runs as a direct call of its op**, in process and under the caller's
  identity, with the op's own validation, limits and read receipts. Before it runs, it
  passes the caller's reach on the part's namespace with the op's role, the read-scope
  rule and the history policy a direct call of the op passes, and leaves the
  `namespace.restricted_access` audit row a direct call leaves, under the part's op with
  transport `composite`. A part in a namespace the caller cannot read answers
  `not_found`, as one in a namespace that does not exist; a read scope the op does not
  keep refuses it `not_permitted`, and a policy rule that denies it `policy`.
- **A part that fails** answers its own status and reason, never a message, and the
  other parts still run. A part bound to one that did not answer is
  `skipped`/`input_unavailable`; one bound to a part that found nothing, or that was
  skipped for that, is `skipped`/`input_empty`, which narrows the call and leaves its
  coverage complete. An op
  limit below what a binding fills, such as `knowledge_fetch_max_items`, refuses the part
  `limit_exceeded` with `rewrite.setting`, `rewrite.limit` and `rewrite.sent`. A list a
  binding fills past the most its field takes is cut to it and named in the part's
  `applied`.
- **The answer.** The call is `ok` when every part answered whole, `unavailable` when
  none answered, else `partial`. Its entry holds `composite` (`name`, the `digest` that
  ran and `receipt`, the hash of the composite, the digest, the bound parameters and each
  part's receipt), `params` as bound, `coverage` with one leg `part:<id>` per part, and
  `parts`. Each part holds its `id`, `kind`, `status`, `reason`, `rewrite`, `coverage`,
  `receipt` (the hash of its op, id, bound request and result), `elapsed_ms`, `applied`
  and `result`, its op's answer. A search part's coverage is its op's; a `live` part's
  result is its call's entry less `id`, `status`, `reason` and `receipt`. The
  `live.query` reply's coverage leg of the call counts the items its parts answered as
  its `hits`, so a call whose parts found some is no empty result.
- **The reply budget.** Each part runs under an equal share of the call's reply budget,
  at least 2,000 characters. The entry then fits the call's share: while it is longer,
  the result of the last part that still holds one is left out (`result` null,
  `truncated` true), and the entry's `cut` names the reason and `dropped` the parts left
  out, with no `next`; a call with a larger `reply_chars` reads them. An entry still
  longer with every result left out is refused `reply_budget_too_small`, with
  `rewrite.min_reply_chars`, the `reply_chars` that serves it sent alone whatever its
  parts take then, and `rewrite.bound_by`. A `live` part stores no handle: rows past its share answer with no
  `next`. Only a part whose result the entry keeps records its read receipts.
- During a rolling upgrade a replica of the previous release answers a composite call as
  an operation that does not exist; an entry without `composite` did not run as one.

### A source's contract

`knowledge.source.list`, `knowledge.source.inspect` and each catalogue card answer a
source's `contract`: its `engine`, each capability word's state (`words`), its
`lag_bounds` in seconds, its `terms`, its `credential_mode`, and each data set's mode: the
rung it is read at (`computed`), its capability and terms ceilings, the namespace admin's
choice (`admin_choice`) and the words one rung up still needs (`missing`). A cache is
never read for longer than the permission lag bound, whatever the choice stored. A
namespace admin is also shown the `spec_digest` of a worker source's assigned profile,
the stored `qualification` report of its spec and why a word is unproven; anyone else
gets `''` for the digest. The terms' `note` is `''` while the card's lint refuses it. The
Library's Mode column shows a source's one data set's rung, or how many data sets it has.
`contract` is null when the source's card could not be read, with the answer noted
partial: `contract_unread` on list and inspect, `cards_unread` on the catalogue, whose
card then reads each data set at `none`.

A namespace admin chooses each data set's rung, tightens a clock's lag bound or the
terms copies are kept under with `knowledge.source.update`, or on assignment with
`knowledge.source.worker_assign`. A choice goes on the source's card and is answered as
`contract`:

```bash
loom call knowledge.source.update namespace=eng name=team-wiki \
  modes:='{"documents": {"name": "rolling", "days": 28}}'
```

A rung the source has not proven, one above what its terms allow, a bound or terms
looser than its spec's, a cache kept longer than the permission lag bound, and the
reserved rung `delegated` are refused with 422 `BAD_CONFIG` and nothing is stored
([source contract](../architecture/source-contract.md#the-admins-choice)). A refused rung
names the unproven words in `detail.missing`; a worker source proves them when a turn
qualifies its spec, a native kind with a release. `null` for a data set removes its
choice, also one the spec no longer declares, whose choice is not read. The card's lint
checks a terms `note`, with no link allowed, and a note it refuses is refused with 422
and reason `description_lint`.

A server without these fields names them in `ignored_args` on `knowledge.source.update`,
and `modes` and `lag_bounds` on an assignment, and the SDKs raise `NotAppliedError`. It
refuses `terms` on `knowledge.source.worker_assign` and its preview with 422
`UNKNOWN_ARGUMENT`, as a near spelling of `items`, and writes nothing: send the terms
with `knowledge.source.update` once every server is upgraded.

`deletion_lag_action` says what reads do once a source's deletion clock is past its
bound: `flag`, the default, shows the clock `behind`; `withhold` leaves the source's
documents out of every read, and makes searches of its namespace scan instead of reading
the vector index, which costs more CPU for each search, until a full listing brings the
clock within its bound
([a source past its deletion bound](../architecture/document-sources.md#a-source-past-its-deletion-bound)).
A mirrored source or a worker copy always withholds, so `flag` is refused for it with
`deletion_always_withheld`.

```bash
loom call knowledge.source.update namespace=eng name=team-wiki deletion_lag_action=withhold
```

### Archived sources

A namespace admin marks a source archived from a date when another source replaces it, and
names the sources that replace it. Archiving stops no sync: the source's copies stay
current and searchable, and each hit of one says the source is archived. An archive holds
from its date (UTC) on, so a later date archives nothing until that day: until then the
hits read `current`, and the card's `lifecycle` has the `status` `current` with the date.

- `knowledge.source.update` (or `.add`) takes `archived_on`, a date (`''` clears it), and
  `preferred_sources`, up to 8 entries, which replace the stored list (`[]` clears it). A
  bare `name`, or the source's own `namespace/name`, must be an active source of the same
  namespace and is stored as the bare name; an entry of another namespace is not checked,
  since whether it exists depends on who reads it. A list that names the source itself is
  refused. Both are card fields ([source cards](#source-cards)), and go in a call of their
  own.
- A whole namespace is archived through `namespace.register`, or for a collection through
  `collection.settings_set`, with `archived_on`, `preferred_namespaces` (up to 8) and
  `archived_down_rank_factor` (0 to 1; null uses the deployment's
  `search_archived_down_rank_factor`, 0.5 by default). A field left out keeps what is
  stored. An explicit null clears `archived_on` and `archived_down_rank_factor`, and
  keeps the stored `preferred_namespaces`, which `[]` clears. These fields are written
  once every replica runs the migration that adds them: until then the call answers
  `503 OVERLOADED` with `reason` `rollout_incomplete` and a 30-second retry, and writes
  nothing.

A hit of an archived source, or of any source of an archived namespace, carries in
`use_guidance.lifecycle` the `status` `archived`, the `archived_on` date and `preferred`,
the replacements as `namespace/name` for a source and `namespace` for a namespace, with
the reason `source_archived` and the next step `recheck_source`. When a source and its
namespace are both archived, the hit names the earlier date and both lists. A document a
newer document replaced reads `superseded`, and any other document `current`.
`preferred` names only what the reader can read: a replacement in a namespace the reader
does not reach is left out, checked on every call, so a reader who loses access stops
seeing it at once. The catalogue card (`lifecycle`), the card of `knowledge.source.list`
and `.inspect`, `namespace.get` and `collection.list` filter the stored list the same way.

`knowledge.search` and `search.query` take `lifecycle`:

| Value              | What the archived hits do                                                                                                                                                  |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `include`          | Keep their rank (the default).                                                                                                                                             |
| `down_rank`        | Each archived hit's score is multiplied by its namespace's factor after any rerank, so a reranker cannot lift it again; `applied` names the factor and where it came from. |
| `exclude_archived` | Left out before the rerank and counted, among the ranked hits rather than the page, in `coverage.trimmed.archived`; `coverage.complete` does not change.                   |

Under `namespace_scope: "all_mine"`, `down_rank` and `exclude_archived` search every
namespace in one pass rather than private first, so a close archived hit never leaves the
public namespaces that replace it unread.
A `down_rank` with `order: "recent"` is served as `include` and named in `applied`, as is
any option other than `include` on a search for another time. When the archives cannot be
read, the hits are served unlabelled, the option is served as `include` with the reason
`lifecycle_unread` in `applied`, and the answer is never complete-and-excluded. The
archives are read on every search, with no cache, so an admin's change shows on the next
one. `lifecycle` is hidden from the `loom_search` MCP tool's schema and served when sent.
In the dashboard, a Library search hit of an archived source shows an **Archived** badge
whose tooltip names the date and the replacements, and the **Archived on** and
**Preferred sources** fields of a source's Edit card dialog set both, sending only the
field that changed. Its list shows
only the replacements the admin can read, so saving a changed list drops a replacement
in a namespace the admin cannot read; changing only the date keeps the stored list. A
server a release behind that ignored the fields is shown as not applied.
`loom knowledge source list` notes each archived source as
`<name>: archived on <date>; use <namespace/name>, ...`, and one whose date is still
ahead as `<name>: archives on <date>`. `loom knowledge source update --archived-on <date>
--preferred <name>` sets them and prints the same line; `--archived-on ""` clears the
date and prints `archived: no`, and `--preferred ""` clears the list.

### Link profiles

A source's link profile says which metadata fields of its items name other items, people
or entities (`links`, field rules), whether the absolute URLs in their prose are
`references` links (`link_edges`, on by default), whether a field rule may name people
(`person_edges`, off by default), which reference rules read each item's title and body
for references and mentions (`extractors`, Loom's shipped rules by id or rules of your
own, with `container` reading an item's own container from its address), which
origins make a link strong (`trust`; a field rule's link of a relation whose authority
class is `strong` is strong too, and any other link is a lead), and, for a `github`
source, which pull requests carry another to an older line (`backports`). Each item's links are
derived from its stored copy, and `knowledge.get` and a search's `expand.links` read
them. An extractor's `key` output writes no link: the sync's write of an item gives the
chunks that hold each match the exact key `<kind>:<value>`
([key outputs](../guides/source-profiles.md#key-outputs)). `knowledge.source.list`
answers each source's `extractors`, with what each matched, linked and dropped since its
version first ran and the items it read in part, and `extractor_defaults`, the rules
Loom ships.

A namespace admin audits an extractor with `knowledge.links.audit`, on Review queue →
Link audits: it draws samples of the version's links, each with the text that matched,
and the admin labels each correct or incorrect. The labels' Wilson lower bound against
`knowledge_extractor_precision_floor` decides how the version's links are read. A rule
Loom ships serves strong links until its labels put it below the floor; a rule of your
own serves leads until its labels pass. A new version starts with no labels
([extractor audits](../architecture/links.md#extractor-audits),
[auditing extractors](../guides/source-profiles.md#auditing-extractors)). `sample` is
refused with 403 `field_class_not_granted` to a request a
[field class](../architecture/sharing.md#field-classes) of the namespace is hidden
from.

`profile` on `knowledge.source.update` is a patch: each key sent replaces that part, a
key left out keeps what is stored, and `[]` clears a list. It is sent alone, with
`dry_run` to preview the change on a sample of up to 200 readable stored items with
nothing written, and without it to apply. A writer of the namespace previews; a
namespace admin applies, and the change is audited (`knowledge.source.profile_changed`).
`knowledge.source.add` takes `profile` too, and a refused profile stores no source; a
profile that fails once the source is stored leaves `profile` out of the answer, and
`degraded` names `profile_not_stored`.
`knowledge.source.inspect` answers the stored `profile` with every default and its
`profile_version`, the form `--profile-file` takes; a stored row it cannot decode, or a
read that fails, leaves both out, and `degraded` names `profile_unread`. A dry run or an
apply over a stored row it cannot decode is refused (409 `profile_unreadable`). A source
worker's own registration takes no profile; a source assigned to a worker subject does,
with no backfill: each copy takes it when it is next written, with the links and facets
its row declares. Its put stores the text it was sent, so such a profile refuses strip
rules and extractors with a key output (`worker_source_rule`)
([links and facets](../guides/document-worker-as-a-service.md#links-and-facets)). The
dashboard edits a profile in a source's details → **Content** → **Link profile**, and
the server CLI with `loom knowledge source update --profile-file <file>` (a dry run
unless `--apply`). The rules, the preview and recipes are in
[source profiles](../guides/source-profiles.md).

A profile's `facets` are rules that read typed field values of each item (a keyword,
enum, number, version, datetime, duration, boolean, person or address) from a metadata
path, a label or path map, a template's heading, title tags, sections, a pattern's
capture or other facets of the item. A value that does not parse to its type is dropped
and counted under its rule, never stored as text, and the first rule that gives a field
a value wins it. The derive stores each item's values, up to
`LOOM_KNOWLEDGE_FACETS_PER_ITEM_MAX` (64), and writes nothing for an unchanged item.
`knowledge.get` answers them as `facets`, by field, and with `explain: "facets"` names
each value's rule and input in `facet_explain`, with its span and an excerpt of the
served text for a value read from the revision served, and the block and its author for
a value read from a machine block. Over MCP a copied document's facet values, excerpts and
block authors are fenced as its text is. A dry run lists each sampled item's facet changes
and drops; `knowledge.source.list` answers each source's `facets_written`, `facets_dropped`
and per-rule counts of its last pass ([facets](../guides/source-profiles.md#facets)).

A profile's `blocks` read machine blocks, such as a bot's verdict in a fenced block or
an HTML comment, as typed keys: the last valid block by an author the rule lists sets
the facets of kind `block`, and a key's `link` states links that are strong only for a
listed author a trust entry names. A block the derive ignores (malformed, invalid, or
by an unlisted author) is listed in the source's `sync.block_issues`
([machine blocks](../guides/source-profiles.md#machine-blocks)). A profile's
`boilerplate` rules strip template text, a heading's section or a pattern's matches,
from each item before the sync stores it: chunks, search snippets, its description and
`knowledge.get` never hold it, and the stored item names the rules that stripped it
([boilerplate](../guides/source-profiles.md#boilerplate)).

### Excluding documents from a source

A source brings in whole folders, spaces or tables, so deleting one copy does not keep
the document out: the next turn uploads it again. `knowledge.source.exclude`
(experimental, `loom knowledge source exclude`) puts the document on the source's
exclusion list instead. Its copy is retired before the call answers, and no turn of
the source stores it again.

```bash
loom knowledge source exclude --namespace fleet-scout --name notes \
  --id source-doc:11111111-2222-4333-8444-555555555555:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255
```

```json
{
  "name": "notes",
  "excluded": 1,
  "retired": [
    "source-doc:11111111-2222-4333-8444-555555555555:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255"
  ]
}
```

A document is named by the address of the source's copy, its `source_uri` as a search
hit and `knowledge.get` show it, so nobody types an upstream id. `--id` repeats; the op
takes the addresses in `add`, and `remove` for the ones to let back in, 1 to 100 over
both. `excluded` is the size of the list after the call (0 for a mirrored source, whose
list is withheld as `list` withholds it) and `retired` the addresses of the copies this
call retired. An address in `add` that is neither a live copy of this
source nor on its list already is refused with 422 (`detail.reason` `not_a_copy`),
which names it, and nothing is written.

- **Which sources.** A source whose copies live in the namespace itself (one assigned to
  a worker subject, and one added with a shared credential), and a mirrored source,
  whose copies live in the namespace's mirror and are retired there. A change of a
  mirrored source's list waits until every live server enforces it (503 `OVERLOADED`,
  reason `rollout_incomplete`). A source worker's registration answers
  `SOURCE_WORKER_OWNED`.
- **Who.** Whoever may remove the source: for an assigned source the subject that
  assigned it or a token that wields `platform_admin`, anyone else being answered
  `SOURCE_MANAGED_BY_REGISTRANT` (403); for a connected source its owner or a namespace
  administrator; for a crawl source a current operator; for a source added with a shared
  credential a namespace administrator.
- **Why and who asked.** `reason` (`privacy`, `legal`, `quality` or `other`, default
  `other`) and `requester` (an email address or a principal; refused otherwise with
  `requester_invalid`) go to the audit row; a requester left out is the caller, whom the
  row names as its actor. `mode: privacy` is refused
  (`privacy_mode_uses_rules`; over MCP, `OP_NOT_ON_MCP`): a removal for good is a
  `document` rule ([below](#exclusion-rules)). A caller without the writer role on the namespace is
  refused by the namespace gate (403), whether or not the source exists.
- **What the list holds.** For each document its address, the upstream's id and its
  title, at most 1,000 documents and 256 KiB. A call that would pass either bound is
  refused with 422 (`detail.reason` `list_full`) and changes nothing: remove entries
  first. `knowledge.source.list` shows the size as `excluded`, and
  `knowledge.source.inspect` the entries as `exclusions`; each of its document rows
  carries `document_id`, the upstream's id. A mirrored source's entry keeps the address
  alone, and `inspect` shows no entry of a mirrored source: every reader of the namespace
  reads `inspect`, and a mirrored copy's title, upstream id and address are only for the
  readers its access admits.
- **An assigned source's turns.** `knowledge.source.worker.put` for a listed document
  stores nothing and answers `unchanged`, so the worker needs no change.
  `knowledge.source.worker.claim` retires any copy of a listed document before it
  answers a turn, which removes one an upload in flight wrote while the document was
  being listed. The claim names the listed documents to the worker, which reads none
  of them: a listed document costs no fetch and takes none of the turn's uploads.
- **A source added with a shared credential.** The copy is retired, and the sync
  worker's turns store no document at a listed address: one is counted among the
  turn's skipped documents and is not fetched.
- **Letting a document back in.** `--remove` (the op's `remove`) takes the document off
  the list and requests a full turn, which stores it again.
- **Audit.** The call writes one `knowledge.source.exclude` audit row with the source,
  the counts, the reason and the requester sent (a principal as stored, case-folded, an
  email address only as its person hash, salted by the org), and each page of retired
  copies one
  `knowledge.delete` row with the reason `excluded`, except a mirrored source's, whose
  retirements write no such row since a mirror's counts are withheld. Neither holds an
  address, an upstream id or a title.

A list Loom cannot decode is never read as empty. An assigned source with such a list is
claimed by no turn, an upload in a running turn answers `CLAIM_LOST`, and `sync.status`
reads `blocked` with the reason `exclusions_unreadable`. Any call of
`knowledge.source.exclude` writes the list again from what the call names, which clears
the state. Removing the source removes its list, and so does deleting its namespace
or removing the namespace's repository, which retire the source.

#### Exclusion rules

The exclusion list is restorable: a listed document's copy is retired and **Let back in**
brings it back. An exclusion rule is the permanent form, for what must never be read
again: a namespace admin adds one with `knowledge.source.set_rules` (`loom sources rules`
from the SDK CLI, or **Privacy and retention…** in the dashboard), and from that moment
the source never fetches an item it matches. A rule matches by kind:

- `title_contains`: a title holding the text, 3 to 64 characters, compared without case
  or punctuation. On a Zoom source it reads the meeting topic only, never Loom's
  `Meeting <id> <time>` title, so a transcript without a topic is reported as not
  checked (`no_topic`) and never matched. On a Slack source it reads the first 200
  characters of a thread's first message as the document shows it, an alert's attachment
  or block words included, never stored.
- `participant`: an attendee by email, or by the name shown in the meeting, which
  matches anyone shown with it (`name_only`), and on Slack a member by `slack_user_id`.
  Zoom needs the participants read scope, Slack `users:read.email` for an email and
  `users:read` for a name (`RULE_UNCHECKABLE`, naming the scope, otherwise); a Drive Meet
  transcript's attendees are read for the check and never stored.
- `meeting` (a Zoom series by its meeting ID) and `occurrence` (one day of it in a time
  zone, read as a UTC window).
- `thread`: one Slack thread by its link, or by `channel_id` and `thread_ts`.
- `document`: one stored copy by its address, or a Drive or Slack link the server
  resolves to it (`unknown_document` when no document of the namespace has that address
  or link, `not_a_copy` when the document it names is not a live copy of this source).
  It records why (`reason`: `privacy`, the default, `legal`, `quality` or `other`) and who
  asked (`requester`: an email address or a principal, the caller by default, refused
  otherwise with `requester_invalid`); the preview hash binds both, and any other kind
  refuses them (`field_not_for_kind`). On a mirrored source it deletes the copy in the
  namespace's mirror; a mirrored source takes no other kind (`rule_kind`). The dashboard
  adds one from the Documents page's **Exclude from its source…**, with the document's
  title as the note, the reason and the requester, and on a Zoom transcript offers a
  `meeting` rule for its series from the dry run's `meeting_id`.
- `author`, `label`, `container`, `path_prefix` and `min_length`: field rules, each
  compared with one field an item carries where the source's kind first carries it:
  before the fetch when the listing holds the field, otherwise after the fetch and
  before the write. So a `min_length` rule, whose text comes only with the fetch, keeps
  an item from being stored, not from being read ([the rule
  kinds](../architecture/source-governance.md#exclusion-rules)).

```bash
loom sources rules add --namespace legal --name board-calls --title-contains "[privileged]" --dry-run
```

The dry run answers what the rule matches among the stored items, with up to 20 samples,
the items it cannot be decided on and why, and the hash. A rule that matches stored items
deletes them for good, with the decisions mined only from them, one hour after the
confirm (`--confirm` with the source's name and `--preview-sha256`); until then the
pending change's cancel (`loom sources rules cancel --cancel-pending <id>`, or the
source row's **Cancel**) removes the rule and deletes nothing. A `document` rule deletes
its copy at once, or when the legal hold that covers it is released. Removing a rule
needs the source's name and reads again, at the next sync, what it excluded and the
store still lists (`returns_now`); what it deleted comes back only if the store still
has it. On a Slack source a preview counts the stored channel-days whose every message
matches in `matches`, and those it would only shorten in `partial`.

Rules apply to Zoom, Drive, Notion, Linear and Slack sources added with a shared
credential, and a `document` rule to a mirrored source too. `knowledge.source.list` and `inspect` answer every reader
`rule_counts` and `excluded_items` (items kept out of the store's current listing, by
rule kind), and a namespace admin `rules` with their values and notes. A rule is deleted
with the namespace and never by a user erasure, since it is what keeps a person's
meetings out; a user erasure blanks the user where they asked for a removal and writes
`<erased>` where they added, confirmed or removed a rule. The design is in
[source governance](../architecture/source-governance.md#exclusion-rules).

### Live reads

`knowledge.source.live` reads one selected resource of a source registered through a
source worker, under the caller's own connection, and answers the text, the source link
and the fetch time, or one closed status. It stores no copy: a live read writes no
document, chunk or memory, so a later search does not find the text. The read does leave
records: one event row with its status and no argument or result, what the worker's
credential backend and the upstream server keep of the read, and the text in the client
that received it
([what a live read leaves](../architecture/mcp-source-worker-boundary.md#what-a-live-read-leaves)).
This is not a guarantee that nothing is retained anywhere: the worker's credential
backend, the upstream server and the client that receives the answer each keep what they
keep.

### Who reads a source's copies

Who reads an imported copy depends on the source, not only on the namespace or
collection it is registered on. Every entry of `knowledge.source.list`,
`knowledge.source.inspect` and every `knowledge.source.add` answer, a dry run's too,
states it in `access_rule`, as codes:

| `reader_policy`             | Who reads the copies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `collection_wide`           | Every reader of the namespace or collection reads every copy, whatever the provider permits: a source added with a shared credential, or one assigned to a worker subject.                                                                                                                                                                                                                                                                                                                                                                                            |
| `source_permission_checked` | At most the readers who meet all three: they read the namespace or collection; the provider's permissions, as the last complete listing read them, admit the person the token reads as (the source's owner, or one of that person's verified emails); and that listing is current. For a source assigned to a worker subject with `access: mirrored`, the permissions are the access list the worker sent with each copy, current while it is younger than the source's `permission_lag_bound_s` ([access lists on worker uploads](../architecture/access-lists.md)). |
| `owner_only`                | At most the source's owner: a connected `notion` source, or a source worker's registration only its owner reads.                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `current_team_access`       | The source's owner, and each member of the collection who links their own account, through that account: a source worker's `live` registration shared with the team.                                                                                                                                                                                                                                                                                                                                                                                                  |
| `unavailable`               | Nobody, for `reason`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `not_stated`                | The answer does not say. It never means nobody: a worker row this build cannot read as a registration, and a source another build wrote, may be served by that build.                                                                                                                                                                                                                                                                                                                                                                                                 |

- `reason`, on an `unavailable` source: `auth_off` (the deployment requires no sign-in,
  so no reader can be checked) or `mirrored_sources_off`
  (`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is off, which stops every connected and
  crawl source and every live read of a source worker's registration). A source
  worker's registration has two more: `worker_copies_off` (a `snapshot` or
  `selected_refresh` registration while `LOOM_KNOWLEDGE_SOURCE_WORKER_COPIES_ENABLED`
  is off, so no copy is written or served; one written earlier stays stored until the
  source is removed) and `worker_paused` (a paused registration, of which every read
  is refused). A `live` registration shared with the team answers `owner_only` while
  `LOOM_KNOWLEDGE_SOURCE_WORKER_TEAM_READS_ENABLED` is off: that switch refuses every
  member's read and not the owner's.
- `limits`, on a `source_permission_checked` source, name the provider's shares the
  check does not follow: `groups_not_expanded` (a share to a group admits nobody),
  `selected_groups_only` (a share to a group admits its members only when the crawl
  selects that group) and `link_shares_not_read` (a share to anyone with the link admits
  nobody).
- A `recording` source whose `config.audience` is `participants` answers
  `source_permission_checked`, with the limit `groups_not_expanded` when it names
  `audience_groups`: each copy's list names the meeting's host, its participants with an
  email and the source's `audience_groups`, read when the copy is written, and the
  source's listing is current while its turns keep opening the meeting store and an
  account stays within the user bound ([a recording source](#a-recording-source)). With
  sign-in off it answers `unavailable` with `auth_off`.
  `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` turned off after its add leaves it
  `source_permission_checked`: its copies are still read through their lists and its
  turns run, as a shared chat or tracker source's are.
- `stores_copy`: whether the source stores copies of what it reads; `null` when the
  policy is `not_stated`. It stays `true` on an `unavailable` connected, crawl or
  shared mirrored source, whose copies are kept and not served. A connected source's
  owner also gets live results from the provider in their own searches. A source
  worker's registration answers `true` only while the sync keeps its copy: an unpaused,
  owner-only `snapshot` or `selected_refresh` registration with
  `LOOM_KNOWLEDGE_SOURCE_WORKER_COPIES_ENABLED` on. It answers `false` for a `live`
  registration, which is read from the provider when asked, and `null` with sign-in
  off and for a `snapshot` or `selected_refresh` registration that is paused or whose
  copies are turned off, which may still hold copies written earlier.
- `later_matches`: whether a later sync pass may bring in documents the items do not
  name now. `false` when every item of a `gdrive` source is one `file`; `true` for a
  folder, shared drive, filter, page, database or project, and for a `recording` source,
  which list a set on each pass. A source assigned to a worker subject answers `true`
  when it lists a container and `false` when it names its documents. `null` when the
  policy is `not_stated`, and for a
  caller who is not shown the items: a reader who is not a connected source's owner gets
  the other four fields. A source worker's registration answers `false` to every
  reader whenever its policy is stated: it reads the resources it selected, in every
  mode, and its mode and interval say how fresh they are.

A sign-in session, and a personal token that reads as its creator, read as that person.
A service account's token, an agent's token and a request on behalf of someone read as
nobody, and get only what the provider shares with anyone.

A server that does not state the rule answers no `access_rule`; read that as
`not_stated`. A caller without the viewer role on the namespace or collection gets the
refusal a collection that does not exist gives, and a refused `add` answers no rule.
`loom knowledge source list` and `loom knowledge source add --dry-run` print the answer
whole, and `loom knowledge source inspect --namespace <ns> --name <source>` reads one
source.

The same rule decides what an entry names of a Slack source's channels, which tell of
the copies as the copies themselves do: a channel only some readers may read shows only
to them, by name alone to an admin it does not admit, and to nobody else
([channels per viewer](#channels-per-viewer)).

### Org-wide and link-shared copies in search

A mirrored copy shared with a whole domain or with anyone who holds its link is read by
every reader its list admits, and found in search and listing only by a reader the list
names: its owner, a verified email it lists or a member of a group it lists. A copy
shared so anyone may find it is found by every reader the list admits. `knowledge.get`
of the copy's address serves it either way, so a shared link keeps working. A source
worker states how each document is shared in the upload's `access.discoverability`
(`owner`, `named`, `group`, `org`, `link` or `public`); a list without it is classed by
its widest entry, `anyone` reading as `link` on a source a worker uploads and as
`public` on one Loom reads itself
([who discovers a copy](../architecture/access-lists.md#who-discovers-a-copy)).

A namespace admin shows a source's org-wide and link-shared copies in search and
listing to every reader their lists admit with `discover_org_wide`:

```bash
loom call knowledge.source.update --namespace team-docs name=drive discover_org_wide:=true
```

`knowledge.source.add` and `knowledge.source.worker_assign` take it too, and
`worker_assign` keeps the held value when a call leaves it out. An update sends it with
no other change (`reason` `discovery_alone`), and a value the source holds writes
nothing. A writer is refused 403 `AUTH_INSUFFICIENT` with "discover_org_wide is set by a
namespace administrator", a crawl source changes only for an admin who also holds
`org_admin` or `platform_admin`, as every change of one does (`CREDENTIAL_REFUSED`), a
source assigned to a worker changes only for the subject that assigned it
(`SOURCE_MANAGED_BY_REGISTRANT`), and a source worker's own registration answers
`SOURCE_WORKER_OWNED`. Turning it on answers 503 `OVERLOADED`
(`rollout_incomplete`) until every live server reads it; turning it off does not wait,
though on a source assigned to a worker either answers the same 503 while a live server
runs a build that does not store the assignment's worker subject, or no heartbeat has
been read ([rolling upgrades](../architecture/rolling-upgrades.md), rule 81).
`knowledge.source.list` and `knowledge.source.inspect` answer each source's
`discover_org_wide`. The dashboard has no control for it yet.

### A person's email aliases

A provider's access list names people by email address, and a person may be known
upstream by an address their Loom account does not hold. An org admin enters that address
as an alias of the person, with `person.alias_add` or under Users → the person →
Aliases. The alias is `pending` and admits nothing until the person proves it: under
Settings → Connected accounts → Your email aliases they press **Confirm** and sign in with
the alias at the identity provider, as its own account. That sign-in signs nobody in. When
the provider vouches for the alias's address, the alias is `verified`, and an access list
that names the address admits the person, as their own verified email does. A grant made
to the address from then on is written under the person's login name, and a grant stored
under the address before the proof admits the person from the proof on, as one under their
login name does. An address with a letter beyond ASCII admits the person through access
lists only: the namespace grant check could not tell that no other account holds it, so
grant such an address again once the alias is verified.

- An address is one person's alias at a time. An address another person holds as an
  alias that is not removed, or that is another account's login name (active or not) or
  verified email, is refused with 409 `alias_taken`, whether an admin enters it or the
  person proves it. A person holds at most `LOOM_KNOWLEDGE_IDENTITY_ALIAS_MAX_PER_PERSON`
  aliases (default 10); one more is refused with 422 `limit_reached`.
- A verified alias admits its person only while the person's account is active with a
  verified email and no other account holds the address. A single sign-on with the
  address makes no new account while a person holds it as a verified alias, so a mailbox
  the identity provider later gives someone else does not sign them in to a second
  account at it. An account that comes to hold the address another way (a link, an
  operator's account) ends the alias's admission.
- `person.alias_remove` marks the alias `removed`, whatever the state of the person's
  account, so the address of a person who left can go to someone else. An access list that
  names the address stops admitting the person from their next read, which resolves their
  aliases uncached. A bot's mapping that names the address, which admits nothing while the
  address is a person's, follows the change within `LOOM_GRANT_CACHE_TTL_SECONDS` (10 s).
  A grant stored under the address stops admitting them as a revoked grant does: at once
  on the server that removed the alias, and within `LOOM_ACL_WATERMARK_POLL_SECONDS` (1 s)
  on every other, as when the person's account is deactivated or another account comes to
  hold the address. A registry row whose write moves no grants watermark (a first write's
  registration, `loom namespaces-adopt`, a new collection's directory row) ends the
  alias's admission at the gate within `LOOM_GRANT_CACHE_TTL_SECONDS` (10 s) instead when
  its owner is the address. A grant made to the address while the alias was verified was
  written under the person's login name, as one made to their verified email is, and
  stays theirs.
- Aliases are entered, removed and proved only once every server of the deployment runs
  a build that reads them (503 `rollout_incomplete` until then). The changes of one
  org's aliases run one at a time: a change that waits past a few seconds is refused with
  503 `GRANT_BUSY` and `retry_after_s`.
- A user erasure deletes the person's aliases and any alias at their login name or at an
  email of theirs that a provider verified, and takes their name off the aliases they
  entered for other people. Another person's alias at an email the user only typed stays.
- `admin.users` lists each person's aliases with their state, and `GET /v1/me/aliases`
  the caller's own.

### Org identity source

An org admin designates one source assigned to a worker, with its identity stream on, as
the org's directory: under Settings → Identity → Org identity source, **Set…** with the
source's collection and name, or `loom call org.set_identity_source` with `org`,
`namespace` (the collection) and `name`; `clear=true` clears it. A source with its identity
stream off is refused 422 `identity_stream_off`. The designation is made only in the org
admin's own sign-in, never by a bot, a service token or an MCP session, and only once every
server of the deployment reads it (503 `rollout_incomplete` until then).

- Its turns load the directory: each group's members, with the members of the groups it
  holds, flattened at most `LOOM_KNOWLEDGE_IDENTITY_NESTING_MAX_DEPTH` levels (default
  10); a member reached only through a deeper path is cut, and so is a group held back
  into a cycle. Each edge between groups that a turn cuts is counted once (`depth_cut`,
  `cycle_cut`). A record's addresses beyond its primary become `verified` aliases of the
  person whose account holds the primary, under the claim check above; an alias whose
  person's record no longer lists it is removed by the next complete turn, even when
  another record lists the address now.
- A mirrored source reads that evidence for its group entries once its admin declares
  `group_evidence: org` on `knowledge.source.update`; the source's Access tab in the
  dashboard shows it under Group evidence. A source assigned to a worker changes only for
  the subject that assigned it (`SOURCE_MANAGED_BY_REGISTRANT`), and a source worker's own
  registration answers `SOURCE_WORKER_OWNED`. A dry run (`dry_run=true`) lists the 100
  most named of the matches between the group entries the source's copies name and the
  directory's groups, the copies naming each entry and the members the directory adds
  beyond the source's own evidence, and counts every match in `groups_matched`, since the
  confirm admits them all; an entry that matches two groups counts twice. The confirm
  sends its `preview_sha256` (409 `preview_required` or `preview_changed` otherwise). An
  entry matches a directory group by its stable id, and by one of its addresses only with
  `authoritative_directory: true`; a group known only by its display name admits nobody.
- A person an erasure keeps out joins no membership and gets no directory alias, counted as
  `kept_out` on `org.identity_source`. An erased address stays held out for good, even once
  the org gives it to someone else.
- A clear retires every membership, directory alias and person the source loaded before it
  answers; if it fails part way, clear again. The designated source's identity stream
  stays on until the designation is cleared. A removed designated source's evidence serves
  until the retirement worker's next passes retire it
  ([org identity evidence](../architecture/document-sources.md#org-identity-evidence)).

### Whether a source's permissions are current

A `source_permission_checked` or `owner_only` source admits a reader only while the read
check holds a current listing of the provider's permissions for it: a complete listing no
older than `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`. `knowledge.source.inspect` answers
that state in `permission_evidence`. Who is answered depends on whose account reads the
source:

- A source connected with one person's account: that person, while their standing on it
  holds. The state says whether their account at the provider still lists the items.
- A `source_permission_checked` source no person owns (one added with a shared
  credential, or a crawl): the administrators of its collection. The state says whether
  the collection's copies are current.

| `permission_evidence` | Means                                                                                                                                                                                                                                                                                                            |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fresh`               | The read check holds a current listing for the source.                                                                                                                                                                                                                                                           |
| `stale`               | It holds none, so the check admits nobody to the copies. One code for any cause: no complete listing inside the bound, a namespace without exactly one live mirror, the owner's connection not confirmed for the request, or a crawl whose approval is not current or whose listing is of an earlier generation. |
| `unknown`             | The state could not be read. Ask again.                                                                                                                                                                                                                                                                          |

Every other case answers `""`: a collection-wide source, a worker source, a connected
source to a caller who is not its owner (an administrator of the collection included),
a token that reads as no person, an owner whose standing lapsed, a source no person
owns to a reader who is not an administrator of the collection or whose grant could not
be verified, a deployment with sign-in off, and a connected or crawl source on a
deployment with permission-checked sources off. `""` is also what a source with no such
state answers, so it confirms nothing. A source that has not finished its first sync
has no listing yet and reads `stale`; a sync that completes its listing makes it
current. `knowledge.source.list` does not answer the state.
`loom call knowledge.source.inspect` prints it, and a source's details in the dashboard
word it in a **Permissions** row.

On a deployment that requires sign-in, an administrator of the collection is also
answered who connected a source, in `owner_subject` of `knowledge.source.list` and
`knowledge.source.inspect`: the person to ask to reconnect it. Nothing else of a
connected source is shown to them.

When a source's copies cannot be read, the cause is answered by its own field, to the
callers entitled to it:

| What is wrong                          | Where it is answered                                                                                                                        | Who sees it                                                                             |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| The account is disconnected            | `connection.list`: the kind's `connected` is `false`                                                                                        | The account's owner                                                                     |
| Sync is turned off                     | `knowledge.source.list`: `enabled` is `false`                                                                                               | Any reader                                                                              |
| The provider lacks a capability        | `access_rule`: `owner_only`, or a code in `limits`                                                                                          | Any reader                                                                              |
| The provider refused                   | `sync.status` of the source; a `collection_wide` source also answers `sync.error`, or `sync.reason` when it is assigned to a worker subject | Whoever is shown the source's details                                                   |
| The permission evidence is not current | `knowledge.source.inspect`: `permission_evidence`                                                                                           | A connected source's owner; the collection's administrators for a source no person owns |

### Syncing a source

Every `LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS` (default 900) the worker first
retires the documents of removed sources an admin asked to delete, then gives each
active source a turn: sources an admin asked for with `sync_now` first, then the
rest from where the previous pass stopped. A source whose namespace is inactive is
skipped. Each turn holds a lease of its own, so two copies of the worker never sync one
source at once.

Every request a turn sends to the upstream draws from the source's
[upstream budget](../architecture/upstream-budgets.md) first (a connected source's is its
account connection's), which every process of the deployment shares, and the probes of
`add`, `update`, `check` and `rotate`, a live search and a person erasure's lookup draw
from the same budget. A turn waits out a refusal of at most 10 seconds that fits its
pass; a longer one, or a `Retry-After` the upstream answers, ends the turn `rate_limited`
with `sync.paused_until`, the time the budget lets the next request out, and the next
turn sends nothing before it (a [Slack source](#a-slack-source)'s pause holds back only
the method it names). When the budget store does not answer, the turn sends nothing more,
charges no file a pass, and ends `upstream_budget_unavailable`; the source is not listed
as failing, and the next pass tries again.
`loom knowledge source list` prints `<name>: rate limited; continues at <time>.` on
standard error while that time is ahead.

A request does not wait for that pass. `sync_now`, an `update` that asks for a full
sync and a verified [change notification](#change-notifications) leave a marker beside
the request, and the `knowledge_source_requests` worker,
which looks for markers every 60 seconds, starts the source's turn: the same turn, under
the same lease, with the same result in `sync`. It does so for a source shown to every
reader of its namespace whose last turn ended `ok`; any other source's request waits for
the sync worker's pass, as does every request while the worker is stopped or the
namespace has an erasure open. A source asked for again soon after a turn waits until
`LOOM_KNOWLEDGE_SOURCE_SYNC_REQUEST_GAP_SECONDS` (default 120) have passed since that
turn finished, and `sync_now` answers the earliest time the turn starts as
`starts_after` (empty when the request waits for the sync worker's pass). The request
is finished once `sync.requested_at` is empty again. The turns started this way handle
`LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN` documents per sync interval between
them, one sync turn's budget, and a source they leave part-way is finished by the sync
worker's pass. They mine nothing: a document such a
turn writes is [mined](#mining-decisions) by the source's next turn in the sync worker's
pass, which also updates `sync.pending_extract`. A workers pod does not count a prompt
turn as a recent turn, so the next pass to reach the source runs that turn.

`loom knowledge source sync-now` records the request from the command line (`--full`
asks for every document, and `--accept-absent` for the full turn that retires what
[a turn held](#turns)) and prints the source, whether the server runs the sync worker,
and when the turn starts:

```bash
loom knowledge source sync-now --namespace docs --name design-docs
```

```text
source: design-docs
sync enabled on the server: yes
starts: after 2026-01-01T00:02:00+00:00
```

**Retrying failed items.** A source gives an item up after three passes in which it
failed. Each failure has a class: `dependency` when the embedder, an extractor, the store
or the upstream did not answer, `item` for the item's own fault
([a dependency that is down](../architecture/failure-and-recovery.md#document-ingest-and-source-sync-while-a-dependency-is-down)).
`sync.failed_counts` counts the items given up in each class and, as `queued`, the ones
waiting for another try. `sync_now` with `retry: ["dependency"]`, `["item"]` or both
records a request whose next turns list the source in full and give exactly the items of
those classes one more try, keeping every other failure; the answer's `requeued` counts
them per class. A class asked for while a retry request for another waits joins it, and
a plain full request already waiting tries them too; `full` or `loom knowledge sync
--full` over a waiting retry request resets every wait. On a large source the full
listing can take several turns, and an item counts as `queued`, never as 0, until a turn
fetches it. `retry` is a namespace administrator's, refused (`VALIDATION_FAILED`, `field`
`retry`) with `full` or `accept_absent` and for a source a worker syncs, whose failed
items the server does not keep. When a dependency recovers, the next clean turn of a
source holding items given up because that dependency failed records the same request
with `["dependency"]` itself. From the command line,
`loom call knowledge.source.sync_now --namespace <ns> name=<source> retry:='["dependency"]'`
sends it; on the dashboard, Health → Sources shows **Retry failed** on a source with
failed items to a namespace admin, one entry per class. A mirrored source keeps its
failed items under its mirror, and its `sync` shows no counts (`failed_counts` is null),
so its row has no **Retry failed**: `sync_now` with `retry` re-queues its items, and the
answer's `requeued` is null, as its counts would describe what the mirror holds.

For a worker source the command adds what becomes of its stored copies ("Stored copies
are kept."), from the answer's `copies`; with `--accept-absent` it prints "An assigned
source's next full turn retires every copy its listing no longer names; a source
worker's registration keeps its copies." in place of that sentence, unless the server
did not read the field. The sentence names both kinds because the answer does not say
which the source is, and a registration holds no retirement. A source worker's
registration that keeps
copies takes the request from its owner or a namespace administrator: its next turn in
the sync worker's pass reads every selected resource once. `loom knowledge source
update --pause` pauses a registration ("Stored copies are kept and are not served while
it is paused.") and `--resume` resumes it; `loom knowledge source remove` prints "Its
stored copies will be removed." or "Nothing is stored for this source." on standard
error, beside its JSON answer
([pause, resume and refresh on request](../architecture/mcp-source-worker-boundary.md#pause-resume-and-refresh-on-request)).

| `starts`                             | The answer                                                            | What happens                                                                                                                                                         |
| ------------------------------------ | --------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `after <time>`                       | `starts_after` holds a time                                           | The request worker starts the turn within a minute of that time. A time that has passed is a turn about to start; a later one is the end of the gap described above. |
| `at the sync worker's next pass`     | `starts_after` is empty, or an older server answers without the field | The sync worker's next pass starts the turn. For a source assigned to a worker subject, that subject's next claim does.                                              |
| `once sync is enabled on the server` | `enabled` is `false`                                                  | The request is recorded, and nothing runs until `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED` is on.                                                                          |

The command exits 0 once the request is recorded. A refusal prints one line, as the
other source commands print theirs, and exits 1. Sync now in the dashboard says the same
after a request: that the sync starts within a minute, the time it starts at, that it
starts at the next scheduled pass (for an assigned source, that its worker starts it at
its next check; for a source worker's registration, that it is read again at its next
turn), or that sync is off on the deployment (for a registration, that nothing runs until
sync and stored worker copies are on). For a worker source it adds the sentence for the
answer's `copies`, and its dialog offers a registration no full listing, which the server
ignores for one. A refresh of a source that was paused after the list was read is refused
with `SOURCE_PAUSED` and reads "Paused: resume it first."

A turn lists the source's files. Its first turn, a turn `sync_now(full=true)` or an
`update` asked for (a later `sync_now` without `full` leaves that request as it is) and
the first turn after `LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` (default a day)
since the last full listing list every file; the others list only the files changed
after the stored stamp: the newest modification time a complete turn saw, but never
later than a minute before that turn's listing started. A file added to a folder with an
older modification time (moved or copied in) is not changed after the stamp; it arrives
with the next full listing. A listed file whose stored copy has the same revision, and
whose chunks are live, is skipped without a fetch, so a write cut between its document
and its chunks is redone. A metadata edit of a stored copy keeps its revision and its
chunks, so the edit stays until the file changes; a copy whose chunks were written
before chunks recorded their revision is fetched and written again instead. A native
document whose stored text still holds its pictures' bytes is the one exception (see
`docs` below). A changed file is fetched and written with `knowledge.upsert`:

| File                                                                           | Text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | Original                       |
| ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| A document (`docs`)                                                            | Exported by the store as Markdown, which holds each pasted picture as base64 text: a line of pictures becomes `> [image-only: N pictures, rationale not extracted]`, a list item, quote line or heading of pictures keeps the marker in place, and a picture inside a line of text is dropped, its alt text kept; fenced code is left as it is. A stored document whose text still holds its pictures' bytes (written by an earlier conversion) is fetched and converted again at the same revision when a full listing lists it, and mined for decisions again; one whose stored text only shows such a definition (in a code sample, which the conversion keeps) is exported once at its revision, nothing is written, and the source's sync state records it so later listings skip it until its file changes. | none                           |
| A deck (`slides`)                                                              | One `# Slide N: <title>` section per slide, so a chunk is a slide: its shapes' text (groups read through, a table one row per line), then `> Notes: …` from the speaker notes. A run of eight or more bare numbers is dropped. A slide whose text is under 120 characters beside a picture, chart or video ends with `> [image-only: N pictures, rationale not extracted]`.                                                                                                                                                                                                                                                                                                                                                                                                                                       | none                           |
| A PDF, `.pptx`, `.docx` or `.xlsx` file, or a Markdown, text, CSV or HTML file | Sent to the [extractor service](../architecture/document-extraction.md) its format is routed to; the artifact's headings become Markdown headings and its code and SQL blocks are fenced, and how much of the file it read goes in the metadata (`extraction_coverage`). With no extractor configured for the format, or one that does not declare it, the file is counted `unconverted` and not written.                                                                                                                                                                                                                                                                                                                                                                                                         | the file's bytes, downloadable |
| A spreadsheet (`sheets`)                                                       | Exported by the store as an `.xlsx` workbook and sent to the extractor as one, so each tab is a `# <tab name>` section in the spreadsheet's tab order. An export the store refuses as too large, or one past 10 MiB (or `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES` when lower), is given up on at once (`too_large`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | none                           |

Each document's address (`source_uri`) is the link the store reports for the file,
without its query, so a `knowledge.synthesize` citation of it reads `<link>#<chunk>`.
Its title is the file's name, its description the first paragraph, its tags
`source-kind:design_doc`, `source:<name>` and, on a repository's trunk code namespace,
the repository's `repo:<id>`, and its metadata the source's kind and name, the file's id
(`ingested_from`), its revision (`source_revision`) and the conversion
(`ingested_format`); a native document also carries a hash of its title and text
(`text_sha256`), which the [mining](#mining-decisions) step keys it by with its
revision, so a copy written again at the same revision with other text is mined again.
Every document a sync writes has the actor `worker:knowledge-source-sync` and the class
`imported`. A live document at the same address that another writer or another source
holds is never overwritten or retired. The source and the address are read again before
each write. A source removed or replaced during its turn stops the turn, which records
nothing. A file whose address another writer holds is counted `skipped`: nothing is
fetched for it when the address is held as the file is listed, and nothing is written
when it was taken during the fetch.

A document is retired only on positive evidence: its file is missing from a complete
full listing and the store, asked about that file, reports it gone, trashed or reached
by none of the source's items (a listing paged while files change can miss one; after a
walk cut at its bound, only gone, trashed or a kind `include` no longer names counts);
its document sits at an address that is no longer its file's; or the source was
removed with `remove(delete_documents=true)`, which removes them for good. A listed file the store gives no https link for is not
written (`no_address`) and counts as missing, so its stored document stays while the
lookup still finds the file. A listing the store marks incomplete (`incompleteSearch`)
has its files written, but keeps the stamp, retires nothing and reports
`listing: incomplete search`. A folder the account no longer sees lists empty rather
than refused, so a full turn first checks every folder, shared drive and filter `in`
folder; while one fails, the turn ends `failed`, still writes the files of the folders
it sees, and retires nothing. A fetch error or a rate limit retires nothing. Each
retirement is a `knowledge.delete` with its audit row, actor
`worker:knowledge-source-sync`. Once a removed source has no documents left, its delete
request is cleared.

A document under a [legal hold](memory/retention-and-erasure.md#legal-holds) is not
retired: it stays live and readable, and its deletion waits on the hold, counted on the
hold by cause (`gone from the source`, `source retired`). A held document already waiting
is not looked up in the store again. A file the listing names again at the same address
stops waiting. A hold on a source synced into the namespace's mirror keeps its copies in
the mirror the same way. A removed source's delete request is cleared once only held
documents are left, and `knowledge.source.remove` with `delete_documents` answers
`documents_on_hold`, the live documents a hold keeps; each waits under the cause `source
removed` and is removed for good at the release. Within 15 minutes of the release the
`knowledge_source_governance` worker starts retiring, up to 1,000 a namespace every 30
seconds, each waiting document that is still the sync's unchanged copy, restorable for 89
days; one a person rewrote during the hold, or whose source was added again, stays
([the release leg](../architecture/legal-holds.md#the-release-leg)).

The stamp moves only when every listed file was handled. A turn cut short (a rate limit,
a failure, its document budget) is listed again on the next pass, and the files it wrote
are skipped by revision. One turn fetches, writes and retires at most
`LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN` documents (default 500), so a large
folder's first sync spans several turns. A turn handles its listed files newest first:
a backfill stores the newest documents first, and a file edited during it moves to the
front of the next turn's listing and is stored at its new revision. Each workers pod
runs up to `LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY` turns at once (default 4), and no
source runs two turns at once
([document sources](../architecture/document-sources.md#any-namespace)). Once the pass's
time runs out no further turn starts, and the next pass starts at the first source that
did not.

What fails for every file is the turn's: the token exchange, the listing, a `401` on any
request (`credential_invalid`), a rate limit, and an extractor whose capabilities cannot
be read. Such a turn keeps the stamp, so the next pass lists the same files again.

A source of any kind holds at most `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` documents
(default 500,000), its stored ones plus the new ones a turn writes. At
that bound a turn tries no new file and notes `too_many_documents` with how many it held
back, and goes on updating and retiring the stored ones. Removing an item or raising the
setting brings a source back under it; a `recording` source, which retires nothing,
comes back only by raising the setting or by `knowledge.delete` of some of its
documents. A held file comes in with the next full listing once there is room (the
periodic one, or `sync_now` with `full`). The count is of the new files the turn did not
try, so it includes any that might never be written (a format no extractor reads), and
only a turn that lists them notes it, so a clean status between full listings does not
mean every file is in. The turn reads the stored copies in pages by address, so a source
over the bound (a lowered setting) still compares every file and retires as usual.

Trouble with one file is that file's:

- A file the store refuses on its own (a `403` or `404` on its export, download or deck
  read: an export over the store's limit, downloads turned off), one over
  `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES` (default 64 MiB), one the extractor
  refuses and one the write refuses are counted `unconverted` with their reason, and the
  turn goes on. Such a file is given up on at once, with the same retries as a file
  given up below, so it costs no fetch and none of the pass bound until then.
- Any other failure on one file (a `5xx` or a timeout on it, its extractor call, its
  conversion, its write) makes the file wait: the turn ends `failed` with the stamp
  kept, and the next pass tries the file again. After three passes on the same revision
  the file is counted `unconverted` instead and is given up on: it is tried again when
  it changes, once on a periodic full listing after each completed one (one more failure
  gives it up again), and on a full sync request (`sync_now(full=true)` or
  `loom knowledge sync --full`), which resets the waits once per request.

A `notion` source's turn follows the same rules, with pages for files. Its listing is
each listed page, the pages of each listed database, read through the database's data
sources (on an incremental turn, only the pages edited after the stamp), and each known
child page. Each request draws from the source's
[upstream budget](../architecture/upstream-budgets.md), which every process of the
deployment shares, at the store's documented average of three a second. A rate limit
(`429`) ends the turn `rate_limited` and pauses the budget until its `Retry-After`
passes, for every process; no turn sends a request before then. A page's revision is its
last edit time and its address the page URL the store reports, so a renamed page moves
to its new address and the document at the old one is retired. A page whose stored copy
has the listed revision is skipped only when that copy was read 90 seconds or more after
the revision; one read sooner is read and written again with its new read time, so an
edit made just before or after a read is not lost to an equal stamp or a clock skew, and
the page is skipped once its stored copy was read past the margin. The stamp trails the
listing by 150 seconds, the minute above plus the 90-second margin, so a database page
read within the margin is listed again by the next incremental turn. The rewrite keeps
each unchanged window's stored vector, so a page read within 90 seconds of its revision
is written once more with no embedding, once in practice, since the next pass reads it
past the margin. A turn handles the pages that changed (no stored copy, another revision or
another address) before such re-reads, so a pass bound spent on them delays no edit. A
stored copy whose revision has no [turn map](#who-wrote-each-part-of-a-page), written by
a build that kept none or one whose map's write failed after the copy, is read and
written again at its unchanged revision like a copy read too soon, until it has one. A
changed page's blocks are read, nested blocks included, at most 300 requests a page, and
turned into Markdown one to one: headings, paragraphs, bulleted and numbered lists,
to-dos (`- [x]`), quotes and callouts as `>` quotes, code fenced with its language,
tables as Markdown tables (the first row as the header row), equations as `$$` blocks,
dividers as `---`, bookmarks, embeds and link previews as links, toggles, columns and
synced blocks with their children inline, and a run of images or videos as
`> [image-only: N pictures, rationale not extracted]` followed by their captions. A
meeting block is a `## <meeting title>` heading followed by its summary, notes and
transcript, each under a `### Summary`, `### Notes` or `### Transcript` heading; the
block points to each section by id, the turn reads them within the page's 300 requests,
and a section that holds no text is left out with its heading. Left out and counted by
type in the document's metadata (`skipped_blocks`): a child database (for a source of page
and database items), a file, a PDF, a link that is not an https address, a synced copy
whose original is not shared with the integration, a meeting section the block does not
point to or the store cannot find (`meeting_notes.summary`, `meeting_notes.notes` or
`meeting_notes.transcript`), and any type the converter does not map. The source's
`sync.skipped_blocks` (on `knowledge.source.list` and `inspect`) holds the sum of those
counts over the pages its last sync pass wrote, replaced by each pass, so the source's
details show what its last pass left out. `ingested_format` is `blocks`, `read_at` is
when the page was read, and `text_sha256` is an exact hash of its title, text and
left-out blocks. The [mining](#mining-decisions) step keys a page by its revision and
that hash, so a copy written again with the same text is not mined again, and one with
other text at the same revision is.

A page's properties, a database row's included, become tags and leading lines of its
copy. Its first status property with a value is its `state:<value>` tag; with none, its
first select with a value is. Each select value and each multi-select option is a
`prop-<property>:<value>` tag, the property name as lower-case ASCII letters, digits and
dashes (at most 26 characters, or `p` and 8 hex digits of its hash for a name with
none). A value is lower-cased, each run of spaces, commas and control characters is one
`-` and characters that render as nothing are dropped, cut to 100 characters; a value with
nothing left is dropped. Each rich-text property with text leads the copy as one
`<Property>: <text>` line (at most 1,000 characters), before the blocks' Markdown. A
page keeps at most 20 such tags (its `state:` tag among them) and 20 leading lines; the
properties are read in name order, so the same ones are kept each time. What a page's
properties lose is counted in its copy's `dropped` metadata, by reason: the tags past the
bound (`tags_over_limit`), the lines past it (`lead_over_limit`) and the values with
nothing left (`value_empty`). A title is the copy's title, and any other property type
(a number, a date, a person, a relation) gives nothing. Only the `state:` and `prop-`
prefixes are written, whatever a property is named, so no property sets a tag of the
namespace's own vocabulary. An edit of a property alone is a new revision of the page, so
its copy is written again with its new tags.

##### Who wrote each part of a page

Every page's copy is written with a turn map of who wrote it: one turn per run of
consecutive blocks one person or integration created, at any depth. A block's turn
holds its own text (a list item's marker and text, a quoted line with its `>`, a table
row's line), never its children's, which have turns of their own; the leading property
lines and the meeting section headings are in no turn. The map's participants are the
page's creator and each block's creator and last editor, once each by their user id; no
email is read or stored. One who last edited a block someone else created is marked as
an editor the store credits to the block's creator, since it does not say what the edit
changed. A page holding a meeting block is a meeting (`source_item_type`
`meeting_transcript`, dated by the meeting's start): its summary is one turn of the
platform's assistant, each `<speaker>: <text>` paragraph of its transcript a turn of the
speaker named (a transcript with no such paragraph gives none, and is counted in the
copy's `dropped` metadata as `transcript_unlabelled`), and its notes the turns of their
blocks' creators; a search hit in it names its speakers as a meeting's do. Any other page
is `other_document`, whose hits name no speaker. The map keys each block's creator by
their page store user id (`uid:notion:<id>`), and every later write of the page leaves
out the blocks of a person a keep-out entry on that key names, keeping everyone else's
whole. The [person erasure](../architecture/speaker-erasure.md)'s preview and erasure take
that id as an upstream id, `notion:<user id>`, and find the person's blocks by it; a
`notion` source answers `no_author_ids` while the request gives none, since no email
finds them and no name does either: a block's turn names no speaker. A page's windows are
cut at its turns' edges, as a meeting's are.

A child page is a document of its own. The child pages a read page holds are kept in the
source's sync state, at most 200 per source (more are counted in their parent's
`skipped_blocks`), and each later turn reads every known child once for its revision; a
child found while a turn syncs its parent, and a grandchild found while it syncs the
child, are synced in that turn. A child page inside a column, a toggle, a list item or a
synced block belongs to the page whose blocks held it. For a page under a block that no
page of the source is known to hold, a full turn's lookup reads the block's parents up
to the page that holds it, at most four requests (each paced like the others): that page
is judged like any holder, the workspace counts as gone, and so does a block the store
answers 404 for: such a block is not shared with the integration, and every block under
the listed pages and databases is, so the page is outside the source; and a walk that
cannot tell (another failure, an unexpected parent, the bound) keeps the document. A
page found under a listed page this way is known again. A page whose blocks could not
all be read (a synced copy of an unshared original) keeps the child pages it held
before. A known child is forgotten in three ways only: its page is read and no longer
holds it; a complete full turn's lookup finds it gone, in the trash or out from under
the source (and retires its document); or a complete full turn read it as not found or
trashed and it holds no document. A failed or cut turn forgets no child it could not
read, and a child found while syncing whose read fails (other than not found) leaves the
turn failed, so it is read again next turn. A page with no text (`no_text`) and one past
the request bound or `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES` (`too_large`) are given
up on until they change. A listed page or database the integration no longer sees, or a
database in the trash, fails the turn and retires nothing, while the pages it still sees
are written. A listed page or child page in the trash is left out of the listing, so the
next full turn retires it. A refusal (`403`) is not evidence that a page is gone: a
looked-up page the store refuses keeps its document, and a known child it refuses stays
known and waits like a file's trouble, failing the turn for two passes and counted
`unconverted` (`child_http_403`) from the third, so it no longer holds back the rest of
the source; the pages under it are not taken for moved. A page is retired after a
complete full listing lacks it and a lookup finds it gone, in the trash, or under none
of the listed pages, the listed databases and the pages that listing had; a child moved
out from under them, and its own children, are retired this way. A database query the
store marks incomplete is an incomplete listing (`listing: incomplete result`). A source
of page and database items keeps its 200-child bound; to read more, use a workspace item.

#### A page store's workspace

A `notion` source with a `workspace` item reads every page and data-source row shared with
its integration, with no bound on child pages. It takes no page or database items, at
most one workspace item, and up to 100 exclusion items in all, and only a shared
integration token: a connected account reads its own pages
(`items: a workspace item reads with a shared integration token; a connected account reads
its own pages`). An `exclude_data_source` item keeps out every row of a data source; it
takes the data source's id or a link to it, and an add or update checks the last 20 it
sends: a database's id is refused with reason `database_not_data_source`, naming the
database's data sources in `data_sources` (the dashboard offers to put them in its
place), and an id the integration does not see is refused
`not shared with the integration`. A database's id stored past those 20 keeps out the
database's rows all the same. Every probe of the source, an add's, an update's, a check's
or a rotation's, leaves the exclusions out of its sample and out of the item count its
`sampled` weighs that sample against. An `exclude_creator` item keeps out every page,
database and data source a person or an integration created, and every page under one:
the rows of a database they created are kept out whoever wrote them. Removing an
exclusion takes its link or either form of its id. An add or update that stores a
workspace item or an exclusion answers 503 `OVERLOADED` (`reason: "rollout_incomplete"`,
`retry_after_s` 30) until every Loom process runs the build that reads them
([rolling upgrades](../architecture/rolling-upgrades.md)), and any change of the items
asks for a full sync. Replacing the workspace item with page or database items drops the
traversal's state.

Every turn first handles again the pages a failure put off (below), then reads what
changed since its own stamp: the search's pages edited after it, newest first. A
data-source row is a page, so the search lists an edited row too. A listed page whose
stored copy has the listed edit is not read, and a row of an excluded data source is not
read at all. When the pass's budget runs out first, the next turn resumes where this one
stopped, and the stamp moves once the whole list is read, unless the search answered a
page of it incomplete: the next turn then lists the same edits again. The turn then goes
on with the current generation, one reading of the whole workspace that spans as many
turns as the pass's budget needs: the search's every page and every data source, then the
pages, child databases and data sources found on the way. Each page is looked up once a
generation (a data source's row arrives whole); one whose stored copy has its revision
has no block read again, and the child pages and data sources it held when last read are
visited in its place. A data source's rows are queried by creation time, a result page at
a time, and a query the store answers incomplete is split in two until it answers whole.
Each page is handled once a generation. A turn that stops on the budget, a rate limit or
a refused token keeps what is left in the sync state, and the next one resumes from it;
one the budget stops reports its `cut_reason` and leaves `last_complete_at` as it was. A
page whose read or write fails on what may pass is read again by the next turn: one whose
blocks or write keep failing until its wait gives up, one whose lookup keeps failing
until it answers. A query that fails is sent again by a later turn, three times in all. A
generation starts when the last one is done and the full interval has passed, or on a
full sync request (once a request); a retry request gives the pages it re-queues one more
try in the current generation.

A page an exclusion keeps out is not written. One whose place cannot be told (a refused or
failed lookup on the way up, or more than 32 parents to look up) is kept as it is, not
written and counted, until the generation reaches it again from a parent it read. Once a
generation has listed everything, each stored page it did not list is looked up: one the
store no longer has, has in the trash, or an exclusion now keeps out is retired, and any
other is kept and read in the next generation. A retirement by an exclusion records
`rule`; one the lookup found gone records `listing`, with the generation's count and
digest. A generation that met a query still incomplete at a window of one second, or a
query that failed its every try, retires nothing
(`workspace reading incomplete: nothing retired`) and records no full reading, so the
next one starts once the full interval since the last complete one has passed.
`knowledge.source.inspect` answers the reading as `sync.traversal`: its `generation`,
`phase` (`listing`, `retiring` or `done`), `started_at`, `done_at`, the entries left in
its `queue` (at most 5,000 pages; pages found past them wait outside it, uncounted),
`checkpoint_at`, whether it went `incomplete`, and its `search_incomplete`,
`partitioned_queries`, `excluded` and `ancestry_unknown` counts. `excluded` counts a page
once as an exclusion keeps it out; a row the search lists in an excluded data source is
never read and counts each time the search lists it, so again when an expired search
cursor restarts the listing.

#### A page store's unshare bound

A `notion` source that holds its own integration token stops serving a page unshared from
the integration within its unshare bound, `kind_options.unshare_bound_s`: 21,600 seconds
(6 hours) by default, up to 604,800 (7 days). Each turn, after its own reading, goes on
with the source's id pass once one is due, half a bound after the last one started: the
pass lists the page ids the store's search returns, fetching no page, then looks up each
stored page the search did not return. A page the store answers not found, in the trash
or archived is retired, its removal record decided by `lookup`; any other is kept, since
the store documents its search as incomplete and a page's absence from it retires
nothing. A page stored at more than one address is decided once each of its copies is. A
page whose retirement already waits on a legal hold is decided, and no pass looks it up
again. A lookup that fails decides nothing, and the pass's next turns ask it again after
the pages not yet asked, until the next pass is due; once only such pages are left then,
the pass ends and leaves them to a later one, so pages the store keeps failing hold back
no other, and the bound counts for each from what it counted from when its lookup first
failed until a lookup decides it. A page unshared after a pass listed it is left to the
next pass, so the bound counts from the start of the last pass to end. A pass looks up at
most 4% of the source's pages; the rest wait for a later pass. The passes look up the
waiting pages in rounds, in id order, each starting after the page the last one reached:
a round ends in the pass whose lookups reach the page it started after, and that pass
starts the next. While pages wait, the bound counts from the start of the first
pass of the last round to end, or before one has, from the start of the pass before the
first that left pages. A rate limit, a refused token or the end of the pass's time stops
the pass; the next turn resumes it from the search's cursor. A rate limit or the end of
the pass's time stops the pass alone: the turn keeps what its own reading completed (its
stamp, a full listing's retirement, a workspace's generation), and a rate limit's `error`
names the pass (`unshare id pass: ...`). A refused token ends the turn
`credential_invalid`. A search cursor the store refuses starts the listing over, once a
turn; a second refusal stops the pass as a failure does.

A pass spends one search request for each 100 pages the search returns. The rate check
counts one lookup for each 100 pages the source stores (a pass looks up as many as 4 for
each 100), and two passes a bound must fit in a quarter of the source's rate budget: its
declared `default` rate, else the store's published one (about 2.9 requests a second).
The search returns every page the integration shares, so a source whose items are a few
pages or databases of a large workspace lists far more pages than it stores; the last
pass's count of them is what the budget is checked against. A pass due
runs in the source's next sync turn, which can end `knowledge_source_sync_interval_seconds`
plus twice `knowledge_source_sync_max_pass_seconds` after the turn before it started: one
turn may start its sync pass and the next end its own. So no bound below twice that holds:
4,200 seconds (70 minutes) at the defaults. An add or update that sets a bound below the
smallest the source holds is refused with 422 `VALIDATION_FAILED`, reason
`cadence_unmeetable`, whose `detail.smallest_s` is that smallest bound, rounded up to a
minute: 5,340 seconds for 100,000 pages at 3 requests a second, and whose `detail.binds`
says what sets it, `turns` or `rate`. A source that grows past its bound after it is set
keeps its bound, and its passes run as often as the turns and the budget let them. An add
or update that sends the option answers 503 `OVERLOADED` (`reason: "rollout_incomplete"`,
`retry_after_s` 30) until every Loom process runs the build that holds the bound
([rolling upgrades](../architecture/rolling-upgrades.md)).

`knowledge.source.list` and `.inspect` answer the pass as `sync.unshare`: the `bound_s`,
when the last pass ended (`last_pass_at`) and its age (`pass_age_s`), the page ids its
search returned (`listed`), the `pages` the source stores, the `smallest_bound_s` it
holds for them and what sets it (`binds`), the pages left to a later pass, those whose
lookup failed among them (`deferred`), and the pages retired past the bound
(`missed`). `loom knowledge source inspect` prints
it in hours and minutes, and the dashboard's source details show it as **Unshare bound**,
with a warning that names what sets the smallest bound once it passes the source's own. A
source past its bound logs a WARNING naming it, never a page, and raises
[`LoomUnshareBoundMissed`](../operations/alerts.md#loomunshareboundmissed). A paused
source runs no pass but still serves its copies, so it falls past its bound and raises
the alert until it is resumed.

#### How a retirement is recorded

Every document a source retires leaves a removal record, which names how the retirement
was decided: `listing` for an item a complete listing lacked and a lookup found gone,
with the listing's item count and digest (the sha256 over its distinct item ids, sorted,
each followed by a newline); `lookup` for an item its own lookup found gone or at another
address; `feed` for a copy a source worker reported gone; `scope_change` for an item that
left what the source reads (a channel dropped, a selection replaced); `privacy_exclusion`
for a document put on the exclusion list; `source_removed` for a source removed with its
documents; and `revocation` for a copy whose access was revoked or lapsed. A source a
worker reads under a reader profile also records the profile's digest, a paused or
removed one included. The source's retirement audit row carries the same fields, and so
does the row of a retirement a legal hold kept back until its release. A record is
written for each page of up to 1,000 documents before their deletes, and settled after
them, so a turn that stops part-way leaves no document retired without its record. A
repository's documents are not a source's: their comparison records only a retirement a
legal hold keeps back, as `listing` with no count or digest.

`knowledge.source.inspect` answers an administrator of the source's namespace
`retirements`: the source's documents removed, purged or held back by a legal hold over
the last 30 days, counted by mechanism and cause, each with its newest time, and its
newest listing decision (when, the pass, the listing's item count and digest, the profile
digest, how many documents it retired). For a source whose copies live in a mirror, only
a platform admin is answered them. `loom knowledge source inspect` prints them as a
block, each digest cut to its first 8 characters, and the dashboard's source details show
them under **Retirements**:

```text
retirements (30 days):
  listing	gone from Google Drive	3	last 2026-12-01T09:30:00+00:00
last listing: 2026-12-01T09:30:00+00:00, 40 items listed, digest 1f3a9c02, profile -, 3 retired
```

### Pausing a source

A namespace admin pauses a source's sync with `knowledge.source.update` and `paused:
true`, sent alone, and resumes it with `paused: false`; a crawl source takes either from
its current operator too. Beside another change of a source Loom syncs itself, `paused`
is refused with 422 `BAD_CONFIG` and `reason: "paused_alone"`, or with the other
change's own refusal when that change is also one set alone: 422 `VALIDATION_FAILED`
`screening_alone` beside `secret_policy`, `secret_allow_patterns`, `exclude_authors` or
`bot_threads`, and 422 `BAD_CONFIG` `card_alone` beside a card field, `reads_as_alone` beside
`reads_as`, `discovery_alone` beside `discover_org_wide`, `recheck_alone` beside
`recheck_after_s` and `rate_alone` beside `rate_budget`, except on a crawl source, which
takes no `rate_budget` and answers 422 `BAD_CONFIG` `rate_budget` first. A pause is meant
for a rollback or an incident: Loom starts no sync turn, probe or live read of the
source, with the exceptions below, and what the source already stored is served as its
clocks allow. While a source Loom syncs itself is paused:

- No sync turn starts: the sync worker's pass leaves it out. No probe, store check or
  turn backfill reaches it, and its change notification channels are not renewed, so
  they lapse.
- Its [media jobs](#transcribed-audio-and-video) wait `source_busy`: a run reads no media
  from the store, sends nothing to the transcriber and writes no copy, and spends no
  attempt. The first run after the resume goes on.
- `sync_now` answers 409 `SOURCE_PAUSED`. A verified change notification, a fresh read
  that found an item changed, an item update or an archive import records its sync
  request as for any source, and the request waits.
- A live search that names the source answers it `unavailable`, and one that names no
  source leaves it out. A fresh read of one of its copies answers `fresh_unavailable`
  `unavailable` only where the source would be read were it not paused: a read refused
  for an unpaused source, and a copy one of the source's exclusion rules removes, still
  answer `not_permitted`, `no_binding` or `excluded`. A search's permission recheck
  serves the hit as last synced and names it in `coverage.recheck_unavailable`, and a
  copy past the source's [recheck age](#a-sources-recheck-age) is withheld as
  `recheck_unavailable`: the source is asked nothing. A live leg is an upstream call
  like a turn's, so it stops too.
- Its copies are searched and read under the same grants, access lists, retention and
  exclusion rules as before, and their clocks run on, since the source takes no listing.
  A [mirrored](#who-reads-a-sources-copies) source's copies are withheld once its last
  listing is older than `knowledge_source_acl_stale_seconds`, until the first listing
  after the resume; its pause answers `copies: "withheld_after_acl_bound"` to say so. A
  namespace source's copies follow its card's `deletion_lag_action` once its last
  complete listing passes the deletion bound, and the `deletion_lag` contract incident
  still opens.
- `knowledge.source.list` and `knowledge.source.inspect` answer `paused: true`, and the
  list's `sync.health` reads `paused` with no `lag_bound_s`; a read's coverage and the
  catalogue card say `paused` too.

Some calls still reach the upstream of a paused source. A turn already running runs to
its end, and a probe, store check or backfill pass that read the registry before the
pause landed may still ask the source once. A media job's read of its media that opened
before the pause streams it to its end; the job's write then waits for the resume. An act
that names the source calls the upstream as it does for any other source: an item
update's probe, `check`, `push_configure` and a credential rotation's probe. So does a
speaker erasure's preview (`erasure.speaker_preview`), which looks up a person's chat
member ids with a paused Slack source's token, since an erasure must not miss a person's
messages for a pause.

A resume changes nothing but the flag: the source's next turn goes on from the cursor
its last turn stored, and a request that waited is served as a new request would be. A
pause and a resume write the update's audit row with `paused`, and the governance
journal records each as the field `sync_paused`. A pause answers 503 `OVERLOADED`
(`reason: "rollout_incomplete"`) while a process of an earlier build still serves
([rolling upgrades](../architecture/rolling-upgrades.md), rule 708).

```bash
loom knowledge source update --namespace docs --name handbook --pause
loom knowledge source update --namespace docs --name handbook --resume
```

The dashboard shows a **Paused** badge on the row of any paused source; its row menu
offers Pause and Resume for a worker source alone. A worker source's pause is its own:
[a source worker's registration](#registering-a-worker-source) stops serving its copies,
and [an assigned source](#a-source-assigned-to-a-worker-subject)'s copies are withheld
and then deleted unless it is resumed.

### Coverage: passes and backfill progress

Every pass over a source leaves a record in `loom.knowledge_source_passes` when it ends:
a native kind's turn, a worker subject's turn at its last commit, and a worker turn that
ran past its bound without one, which the source's next claim records as `failed`. A
record holds the pass's `engine` (`native`, `worker`, `mapped`, `table`, `push` or
`crawl`), what started it (`schedule`, `request`, `full`, `hint` for a change notice a
turn read early, `qualify` for a qualification turn), whether it ended its listing,
its `status` (`ok`, `partial` for a listing that goes on in the next pass, `failed`, or
`held` while governed state or the share guard holds it back), its start and end, and
its documents listed, written, unchanged, retired, failed and withheld. A source whose
copies live in a mirror records its counts under the mirror's name and only its codes
and times under its own namespace. Records are written once every replica runs the
build that adds the table, and kept 90 days; an erasure of the namespace deletes them.

A source's sync state keeps its current listing beside them: when its first pass started,
the pages and documents its passes read, the upstream's estimate of its documents when
the reader gives one (a table reader counts the scope's rows as a listing from the
table's start begins), and when it ended. A listing that takes many passes, as a backfill
does, adds what each pass read past where the last one stopped: a worker's pages after
its checkpoint, a Linear team or workspace source's issues and other data sets as its
streams read on from the page each was reading, a GitHub source's issues as each
repository's listing reads on from its stamp, a recording source's meetings as its walk
of a scope's users goes on, a Notion workspace's pages as its traversal handles each the
first time in a generation, a Slack source's channel history as its walks read it a
stretch further down, each channel's history once, as its newest walk counted it, even
when a full sync or a due walk starts it again. What every pass lists again, a native
kind's documents from its own stamp and a Slack source's recent days, counts once, as
the most one pass listed. A Slack source's listing ends only once no walk of a channel it
reads is open, a Notion workspace's once its traversal's generation is done, and a Linear
team or workspace source's once every team it reads issues of has had them read whole.

Only a pass that lists the source from its start begins a listing: a full pass, a pass
that starts a Slack channel's walk or a Notion workspace's generation, the first pass of
a GitHub source or of a Linear team or workspace source, a source worker registration's
pass that reads every resource it selects, and a worker pass that starts from no
checkpoint, as one after the assignment changed, or that is full. A full pass of a Linear
team or workspace source lists ids alone, and one of a registration reads only the
resources that are due, so neither begins a listing. A pass that starts reading a team a
Linear source gained goes on with the listing that ended, which reads `so far` again
until that team is read whole. Every other pass lists only what changed since: it leaves
a record and counts toward the write rate, and a source past its backfill keeps showing
its last complete listing. A source synced before the build that keeps listings shows no
listing until a pass lists it from its start. A native pass that listed nothing and did
not end `ok` leaves the listing as it was. `knowledge.source.list` and
`knowledge.source.inspect` answer it as `progress`:

| Field                                        | What it holds                                                                                                                                                                                                                                                                                                                                                                                                                              |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `engine`                                     | How the source is read, as a record names it                                                                                                                                                                                                                                                                                                                                                                                               |
| `scope`                                      | `all` for a source with a shared connection or assigned to a worker subject whose copies every reader of the namespace reads, and for any source to a platform admin whose request is not narrowed to an audience; otherwise `admitted`, with every other figure null                                                                                                                                                                      |
| `pages_listed`                               | Pages a worker's listing committed; null for a listing the server's own sync reads, which counts no pages, and once a pass of the listing came from a worker that counts none                                                                                                                                                                                                                                                              |
| `documents_done`, `documents_total_estimate` | Documents the listing read, and the upstream's estimate of its total, null when it gives none; a worker turn that runs adds to a listing that runs as if it ended now                                                                                                                                                                                                                                                                      |
| `rate_per_hour`                              | Documents the source's passes wrote in the last hour; null with no record in it                                                                                                                                                                                                                                                                                                                                                            |
| `items_done`, `items_total`                  | Of `items_total` items, the `items_done` read whole, as the last pass left them: a Slack source's channels whose walk finished with none open since, of the channels its walks read; a Linear team or workspace source's teams whose issues were read whole, of the teams it reads issues of; a Notion source's listed pages and databases, and a Linear project source's projects, that its last pass read whole; null for any other kind |
| `listing_started_at`, `listing_ended_at`     | When the listing started, and when it ended (`''` while it runs)                                                                                                                                                                                                                                                                                                                                                                           |

`last_good_pass` lists the source's newest pass of the last seven days that ended `ok`,
one per engine, with its counts, to a caller shown the source's `sync`; where `progress`
answers `admitted` it shows only the pass's codes and times, with every count 0.
`sync.last_full_at` and `sync.first_full_at` say when a full listing last and first
completed, for every source; a mirrored source answers them, as times, to every reader
shown its `sync`. `knowledge.source.list_org` answers the same four on each synced row,
as `first_full_at`, `last_full_at`, `progress` and `last_good_pass`, with the figures the
source's `knowledge.source.list` entry answers the caller ([every source's
health](#every-sources-health)). `knowledge.catalog` answers `progress` on each card when
`fields` names `progress`, with the card's own `engine` word, and for a mirrored source
the documents the caller may read.
`loom knowledge source list --progress` prints one row a source:

```text
SOURCE       ENGINE  FIRST COMPLETE             LAST COMPLETE              PROGRESS                                  WRITTEN/H  LAST GOOD PASS
design-docs  native  2026-11-02T09:00:00+00:00  2026-12-01T09:30:00+00:00  1,204 documents                           12         2026-12-01T09:30:00+00:00
orders       table   —                          —                          40 of ~120,000 documents, 2 pages so far  1,210      —
```

A listing that runs reads `so far`; one that ended keeps its count until the next one
begins. An answer whose sources carry no `progress`, from a server that does not report
it, makes the command say so on standard error. The dashboard shows the same words in
the source list's Progress column, under Coverage in a source's details and in Health →
Sources' Progress column, with the rate after them as `· 1,210/h`, and when the first
and the last complete listing ended; Health → Sources shows the first under **First
complete**. The metric `loom.source.pass_records` counts the records by `result`.

#### What the last full listing did not read

Each complete full listing of a source records what it saw and did not read, and why, and
`knowledge.source.list` and `knowledge.source.inspect` answer it as `unread` to an admin of
the namespace; anyone else gets `null`. A delta pass changes nothing, so the record always
describes the last complete full listing.

| Reason             | What was not read                                                                                                                                                                              |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `excluded`         | An item a rule or the retention kept out, a Slack channel the follow item's patterns refuse, or a document a person erasure keeps out                                                          |
| `not_member`       | A Slack channel the app is not in                                                                                                                                                              |
| `shared_channel`   | A Slack channel shared with another organisation                                                                                                                                               |
| `pending_notice`   | A followed Slack channel waiting for its notice                                                                                                                                                |
| `over_cap`         | A Slack channel past the follow limit, or documents a worker's listing left past its cap                                                                                                       |
| `acl_stale`        | Documents a worker did not send because their access list is older than the source's permission lag, which an assignment that states none takes from `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` |
| `ignored_label`    | A `github` issue or pull request with a label the repository's `ignore_labels` names; its `rule_id` is `label:<name>`                                                                          |
| `creator_excluded` | A `notion` workspace page whose creator an `exclude_creator` item names; its `rule_id` is `creator:<index>`, the item's position in the source's items, never the person                       |
| `too_large`        | Documents a worker did not send because they are over the size a copy may have                                                                                                                 |
| `over_budget`      | Documents not imported because the model gateway refused the embedding call for the namespace's identity                                                                                       |

`unread` holds the listing's id (its pass id), when it was recorded, exact `counts` by
reason, `uncounted` for a reason whose count could not be read, and `items`: on list and
inspect one line per person-erasure entry that kept documents out (`rule_id` `person`, the
entry's id, its date and how many documents it held, never an address), and on inspect
then a sample of the addresses, at most 500 a part, drawn evenly across the reasons.
`truncated` says the sample leaves out an address the listing noted, or on inspect that its
rows expired, 30 days after the listing. A worker source records its counts only, with no
address.

The items of a mirrored source and of a Slack source that reads private channels are
private entries: a platform admin sees them summed with the rest, and for such a source
every other admin gets `private_only: true` and no counts, never a record that reads as
nothing missed. A Slack listing, a `notion` workspace's reading and a `github` source's
repository listings span many turns, and their counts of items kept out one by one
(`excluded`, `ignored_label`, `creator_excluded`) cover only what the turn that ended the
listing kept out; when that Slack turn could not list every channel of the follow item,
`excluded` is in `uncounted`. A summary that could not be read answers `null` and names `unread_failed` in
`degraded`. `loom knowledge source list --unread` prints one row a source:

```text
SOURCE       LISTING                    NOT READ
design-docs  2026-12-01T09:30:00+00:00  excluded=3, too_large=1
orders       —                          —
shares       —                          platform admins only: every item of the source is private
```

`loom knowledge source inspect` prints the summary, the keep-out lines and the first rows
of the sample under "Not read". The dashboard shows them under Coverage in a source's
details, to an admin of the namespace. The metric `loom.source.unread_items` counts the
items each record did not read, by `reason`.

### Change notifications

A `gdrive`, `notion` or `linear` source shown to every reader of its namespace can have
its provider notify Loom of a change, and a `slack`, `recording`, `github` or `linear`
one can take the notifications of a sender that signs them as
[Standard Webhooks](../architecture/source-push.md#standard-webhooks-change-hints), so an
edit is searchable after one gap at most and the turn that reads it, without waiting for
the next pass. A source under a hold, which
the bounds below describe, waits for the hold's end instead. A notification is a hint:
it asks for the source's turn, writes no content, and chooses nothing the turn reads.
The pass every sync interval stays behind every source and serves a notification that
was missed ([design](../architecture/source-push.md)).

A source read through a source worker in `selected_refresh` mode refreshes a resource
early when its server says the resource changed: each sync pass asks the source worker
which selected resources the server named, and reads those in that pass instead of at
their interval. It needs no setup and none of the settings below, and the notice is a
hint: it retires no copy and confirms no access
([change notices](../architecture/mcp-source-worker-boundary.md#change-notices)). With
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS` at 3,600 or more nothing is asked, since
the source worker watches for an hour at most after each call, and every resource is
read at its interval.

An operator turns notifications on with two switches and a public address:

| Setting                                   | What it does                                                                                                                                                                                 |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED=true` | Runs the sync worker and the `knowledge_source_requests` worker, which starts the turn a notification asks for.                                                                              |
| `LOOM_KNOWLEDGE_SOURCE_PUSH_ENABLED=true` | Allows setup, answers the providers' callbacks and renews `gdrive` channels. While it is off a callback is refused and every source keeps polling.                                           |
| `LOOM_PUBLIC_BASE_URL`                    | The deployment's HTTPS origin, with no path. A provider posts to `<origin>/hooks/knowledge/<namespace>/<source id>/<setup>?org=<org>`, so that path must reach the server from the provider. |

A namespace administrator then sets up each source, from its **Push notifications**
menu item in the dashboard, whose **Signing** choice picks Standard Webhooks for a
`linear` source, or with the three operations:

| Source kind                              | Setup                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `gdrive`                                 | `knowledge.source.push_configure` creates the channels for the account and up to 19 shared drives it belongs to and answers `active`. There is nothing to choose at the provider.                                                                                                                                                                                                                                                          |
| `linear`                                 | `push_configure` answers `pending` with the notification address (`callback_url`). Create a webhook in Linear with that address, subscribed to Documents and Projects (and Issues and Comments for a source of teams), then call `knowledge.source.push_confirm` with the answer's `generation` and the webhook's `signing_secret`.                                                                                                        |
| `notion`                                 | `push_configure` answers `pending` with the notification address. Add it to the Notion connection, subscribed to the page, database and data source events. `knowledge.source.push_status` with `reveal_challenge: true` shows the verification token Notion sent; verify it in Notion, then call `push_confirm` with the `generation` and the `challenge_fingerprint`.                                                                    |
| `slack`, `recording`, `github`, `linear` | `push_configure` with `scheme: standard_webhooks` answers `pending` with the notification address. Give it to a sender that signs change events as [Standard Webhooks](../architecture/source-push.md#standard-webhooks-change-hints), then call `push_confirm` with the `generation` and the `whsec_` secret the sender signs with as `signing_secret`. A lifecycle event asks for a full turn, every other event for an incremental one. |

From a terminal,
`loom knowledge source push enable --namespace <ns> --name <source>` sends
`push_configure`, `loom knowledge source push status --namespace <ns> --name <source>`
prints the setup's state and its generation (`--reveal-challenge` also prints the
verification token a pending `notion` setup holds),
`loom knowledge source push confirm --namespace <ns> --name <source> --generation <n>`
confirms it, with `--challenge-fingerprint <value>` for a `notion` source or
`--signing-secret-file <file>` for a `linear` one or a Standard Webhooks setup
(`enable --scheme standard_webhooks`), whose secret is read from the file or standard
input and is never an argument, and
`loom knowledge source push disable --namespace <ns> --name <source>` ends the setup;
`enable`, `confirm` and `disable` write at once.

[Event types to subscribe to](../architecture/source-push.md#event-types-to-subscribe-to)
lists each event and what the turn it asks for does. Issue and comment events ask for
nothing.

To check that it works, edit a document of the source at the provider.
`knowledge.source.push_status` then answers a `last_delivery_at` within seconds: the
time a verified notification last recorded a sync request for the source. Once the turn
has run, `sync.last_synced_at` of `knowledge.source.inspect` moves and the edit is
searchable. A notification that arrives while a request already waits joins that request
and leaves `last_delivery_at` as it is, so under a run of notifications the time is that
of the first.
`push_status` also answers `hint_share`: since a notification first started a turn, of
the documents that notifications' turns and scheduled turns wrote, the share that
notifications' turns wrote. A turn a person asked for counts on neither side. A share
that stays low says that polling finds the changes first.

| `status` of `push_status`  | Meaning                                                                                 | Remedy                                                                                                        |
| -------------------------- | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `disabled`                 | The source has no setup: none was made, or a rotation, an update or a removal ended it. | Call `push_configure`.                                                                                        |
| `pending`                  | The provider's side is not confirmed yet.                                               | Finish the kind's steps above. `push_configure` again starts over with a new address.                         |
| `active`                   | Verified notifications ask for the source's turn.                                       | None.                                                                                                         |
| `expired`                  | A `gdrive` channel passed its expiry without a renewal.                                 | Call `push_configure` again, and check in the worker status that `knowledge_source_push` runs.                |
| `obsolete`                 | The source's credential or items changed after the setup.                               | Call `push_configure` again; for `linear` and `notion`, give the provider the new address.                    |
| any, with `enabled: false` | The deployment's switch is off: every callback is refused (403).                        | An operator sets `LOOM_KNOWLEDGE_SOURCE_PUSH_ENABLED=true`. A setup can still be read and disabled meanwhile. |

Three bounds limit the turns and the documents that notifications cost, however many a
provider sends:

- A source gets one turn per `LOOM_KNOWLEDGE_SOURCE_SYNC_REQUEST_GAP_SECONDS` (default
  120). A notification that arrives while a request waits adds nothing, and one that
  arrives during the turn asks for one more turn. That turn starts after the gap when
  the turn before it wrote or retired a document, and after the hold when it did not.
- A turn a request started that ended `ok` and neither wrote nor retired a document
  holds the source's next such turn for one sync interval
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`), so notifications about items outside
  the source cost one turn per interval. A turn that writes or retires a document ends
  the hold, and so does a person's request (`sync_now`, `update`,
  `loom knowledge sync --full`), which is never held.
- All the turns requests start handle `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`
  documents per sync interval between them, and a source whose last turn did not end
  `ok` gets no turn from a notification: its request waits for the pass.

These bounds limit turns and documents, not callbacks. The callback route has no rate
limit: each notification costs the check of its proof and, once the proof holds, a few
point reads.

A deployment with no public address keeps polling. A job that learns of a change, such
as a hook in the provider's own automation, can call `knowledge.source.sync_now` for the
source instead: it leaves the same marker under the same gap and document bounds. Its
token needs the administrator role on the namespace of a source shared with that
namespace.

### Mining decisions

After every source's turn, the same pass mines for decisions each of the source's
documents whose stored revision is not the one last mined for it, oldest first, with
the extraction `loom decisions extract --apply` runs
([extract decisions from a document](tasks-and-decisions.md#extract-decisions-from-a-document)).
The revision a document was mined at is recorded only once its extraction is done, so a
document written by a turn that failed or was stopped is mined on a later pass, as is
one synced while no extraction ran. The rows go to the source's namespace, each citing
its document in `source_resource_id`, written through `decision.record` as agent
`loom-decisions` with the actor `worker:knowledge-source-sync` and the audit row the
transport would write.

A source added with a shared credential is mined unless its `mine_decisions` is off.
`mine_decisions: false` on `knowledge.source.add` (`--no-mining` on
`loom knowledge source add`, or the **Mine decisions from these documents** switch of
Add a source) registers a source whose documents are written and searched and never
mined: one of reference pages or exported records that state no decision.
`knowledge.source.update` takes `mine_decisions` alone or with an item change
(`--mining` or `--no-mining` on `loom knowledge source update`, or the same switch in
Edit items, which the dashboard offers for every kind but `recording`); the switch alone
runs no probe and asks for no listing.
Turning it off stops the pass before its next document and deletes nothing: the
decisions already mined stay, and a later write of their document no longer revises
them. The source's `sync` then shows no `pending_extract` and no reason for a wait.
Turned on again, the next pass mines each document whose stored revision is not the one
last mined. A Slack source is the exception: each channel it reads records whether the
notice its members were told named mining, and once mining is on, a channel told a notice
without it is read and not mined (status `mining_pending_notice`) until an admin confirms
the new notice in it ([turning mining on](../guides/slack-channels.md#turning-mining-on)).
Turning mining on for one waits for every process to run a build that holds such channels
back (`OVERLOADED`, `rollout_incomplete`). `list` and `inspect` answer `mine_decisions`
for every source. It is `false` for a mirrored source and for one assigned to a worker
subject, which are never mined, and `knowledge.source.update` refuses `true` for those
(`BAD_CONFIG`). On a source of the `crawl` credential mode it also refuses `false` named
alone (`BAD_CONFIG`): the switch changes nothing there, and an update of such a source
registers it again.

Nobody has to confirm a row: an unpinned extracted row is served as it is, and a later
write of the document revises or retires the extractor's own rows. A frozen row (pinned,
attested, edited since it was mined, restored by a person, or with a recorded outcome:
[the frozen rule](../architecture/decision-lineage.md#the-frozen-rule)) is never
rewritten: it is tagged `source-changed` and counted `flagged_pinned`, and
`loom decisions extract` without `--apply` prints the body a maintainer may record
instead.

Each mined decision records the document it was mined from in a lineage edge: the
section, the quotes that ground it and the document's revision
([decision lineage](../architecture/decision-lineage.md)). A mining turn reads the rows it
mined from a document through those edges, and the `decision_cascade` worker writes the
edge of a decision that has none, such as one an older build mined. A frozen decision
that worker finds with its document gone gets a `kept` edge and reads "source gone":
`use_guidance` answers `freshness.source: missing` for it, and `curator.status` and the
worklist's `evidence_changed` kind list it `source_gone`, and `memory.get` and
`memory.get_by_id` answer `source_gone: true`.

A decision mined from a meeting transcript or a Slack conversation cites the turn of each
quote: its edge's quotes, up to six with the outcome's first, take the speaker, the time
said, the offset into the recording file and the permalink from the document's turn map,
never from the model. A document read without its hidden passages stores its quotes
without a turn or character range, since the text read no longer lines up with the
revision's. The decision is written with `valid_at` set to when its outcome quote was
said, else to the conversation's time. Every read serves where a decision came
from in `origin` (`meeting`, `chat`, `email`, `issue`, `document` or `recorded`), and the single-row reads
and the decision reads its outcome quote in `quote`
([where a decision came from](tasks-and-decisions.md#where-a-decision-came-from)).
A meeting decision's edge also holds its check flags: the numbers, names and glossary
terms of its text and quotes, and the words close in spelling to a glossary term, for a
person to check against the recording. The pass reads the namespace's glossary and entity
types once per document for them, and calls no model
([check flags](tasks-and-decisions.md#check-flags)).

#### A conversation's decisions

A meeting transcript, a Slack thread or channel day, an issue thread and an email thread
are mined as a conversation; a pull request's description is mined as its own kind, and
any other document as a design document. Each decision mined from a conversation takes
one of the namespace's decision categories: the list its `decision_categories` holds,
else the defaults `product`, `engineering`, `operations`, `commercial`, `people` and
`policy`. A category the model names that is not on the list reads `other`, unless the
decision restates one already recorded from the conversation, which keeps its category
and so its key. A change to the list applies to decisions mined from then on; those
already mined keep theirs.

An admin sets the list on a namespace with `namespace.register` and on a collection with
`collection.settings_set`: at most 24 categories, each up to 40 lower-case letters,
digits, spaces, `_` and `-`, stored each once with runs of spaces collapsed. An empty
list stores none, so the defaults apply again. `namespace.get` and `collection.list` read
it back, and the settings dialog's Governance tab edits it as **Decision categories**
([dashboard](dashboard.md)). A write that sets it is refused with 503
`rollout_incomplete` until every live server runs the build that keeps it.

```bash
loom call collection.settings_set org=acme namespace=col-plans decision_categories:='["billing", "data platform", "hiring"]'
```

A decision mined from a conversation names a person only where a quote says so. The
model proposes a decision maker, an owner and a due date, each with the quote that states
it; Loom stores one only when that quote is found in the conversation's text within one
turn, that turn names a speaker and a person wrote it (a bot's, an integration's or an
agent's turn states no one), and a verb the quote holds says it of the person the model
proposed, `I` reading as the speaker. Each verb is read in the whole sentence that
holds it, so a condition or a question the quote leaves out still counts: quoting "I'll
ship it Friday" from "If the load test passes, I'll ship it Friday." commits no one. A
sentence ends at a closing mark, a blank line, a list item's line or the dot after a
lettered option ("plan B."); one line break continues it, as a wrapped line does, and the
dot of an initial or a common abbreviation ("J. Smith", "etc.", "Dr.") ends none. A list
item is also read with the sentence that introduces its list, the last one before its
first item unless that one asks a question: under "If staging is green:" or "If staging
is green, here is the plan.", the item "- I'll run the migration" commits no one. People
joined as a group ("Dana and Sam decided", "Dana and I will", "assigned to Dana, Sam and
Lee") name no one person:

- **Decision maker**: "P decided", "P made the call", "P signed off", "P approved", "we
  agreed with P's call", or "I decided" said by P. Whoever announced, summarised or
  proposed the decision is not its maker. A questioned sentence names no one, nor does
  one hedged, conditional or negated before its verb ("Maybe P decided", "I think P
  approved it", "we did not agree with P's call", "Nobody agreed with P's call", "I
  don't think P approved it"), while a "nobody" of another clause does not ("Nobody
  objected, so we went with P's call" names P). What was decided may itself be hedged or
  negated: "P decided we should not ship" names P.
- **Owner**: "I will" or "I'll" said by P, "P will", "P owns" or "assigned to P". A
  hedged, negated, conditional or questioned sentence ("maybe", "should", "I'd", "I
  guess", "someone", "assuming", "as long as", "in case", "I will not", "is not assigned
  to P", "P will no longer own it", "Will Dana take it?") commits no one, nor does a
  group ("we", "the team"). The whole sentence counts, each of its clauses: "If the load
  test passes, I'll ship it" commits no one.
- **Due date**: the date the owner committed to, so only beside an owner a quote states,
  only from a quote said in the same turn as the owner's (a date another speaker asks for
  is no one's commitment), and only in a sentence that ties it to the owner's commitment:
  the commitment nearest before the date in its sentence, else the first after it, must
  be the owner's. Said by Quinn, "Sam will review it and I'll ship it Friday" gives Sam
  no due date, and "I'll update the form. Legal needs it by Friday." gives Quinn none.
  That sentence must state the commitment plainly ("If the load test passes, I'll ship it
  Friday" and "I'll ship it by Friday?" set none), and the whole date wording the turn
  holds around its words, less a leading "by" or "on" and "the" or "this", must be one
  of: an ISO date, a day name (the next such day after the day the quote was said),
  `today`, `tomorrow`, `end of week` (its Friday), `next week` (its Monday) or
  `end of month`, read on the day the quote was said in `LOOM_DEPLOYMENT_TIME_ZONE`
  (default UTC). A turn that keeps no time of its own, as on a meeting page, is read on
  the day the meeting was held, never the day the page was last edited, and with neither
  a relative date sets none. Other wording ("by the end of next week", "Friday after
  next", "next Friday", "on Fridays", "Friday the 13th", "Friday, March 20") sets no due
  date, even where the quote holds only its "next week" or "Friday", while words after
  the date that place it against no other day leave it as it is ("by Friday, before the
  freeze" is Friday); the turn's words for the date are kept in `due_text`.

Each is stored with basis `stated`, the person by the name the quote gives, less any
capitalised words before the name the model proposed ("Ultimately Dana decided" stores
Dana) ([who decided, who owns it](tasks-and-decisions.md#who-decided-who-owns-it)), and
with the person keys of the conversation's participant the quote names, which the
conversation's writer identified: the speaker for `I` or the speaker's own name, else
the one participant of that name, else the one whose name holds it ("Dana" of "Dana
Smith"). A name no participant answers to, or several do, is stored with no keys, and a
name is never looked up anywhere else. A keyed person gets the decision's
`decision:maker:` or `decision:owner:` tags, which the owner and maker filters and person
erasure read. An issue thread whose head names one assignee (`Assignee: <name>`, which
a Linear issue's document holds) and no quoted owner gives that person as its decisions'
owner with basis `field`: a lead, unconfirmed until a person confirms or corrects it,
keyed as the thread's participant with that display name, or by name alone when the
assignee never wrote in the thread. A line that lists people ("Dana, Sam", "Dana and
Sam") or holds a placeholder for no one ("Unassigned", "none") gives no lead; a writer
leaves the line out, or empty, for an issue no one is assigned. A mined decision with no
attribution stores no decision maker: the mining agent is only its writer. Until every
live server keeps the people fields, a mined decision stores none of them.

Each run of a conversation sets the people of the decisions it restates as well as the
new ones: a decision mined before every server kept people, or restated in a thread that
has since named its owner, gains them, while the rest of its row stays as it is. A stated
decision maker, or a stated owner and the due date it committed to, that a later run's
reply leaves out is kept while that run restates the decision as stored; a run that
finds the decision changed records only the people its own quotes state of it. An
assignee lead is read from the issue's head as it is on each run. A decision whose
outcome is recorded keeps the people it has, since recording it again would lose the
outcome.

A decision mined only from documents that have all left every read (deleted, moved to
another namespace, retired by a sync or a source's removal, expired) is retired by the
same worker at its next pass: tombstoned with no content refusal, so the document mined
again brings it back as a new row. A frozen decision stays with a `kept` edge. A
decision whose document was removed for privacy is purged instead, with every version
and copy. A frozen one stays, with its quotes of the removed document emptied; one
marked wrong is purged even when frozen
([the cascade](../architecture/decision-lineage.md#the-cascade)).
`decision_cascade_enabled` off stops the retirements; the edges are still written.

The model calls bill the source's namespace (operation `worker.knowledge_source_sync`
in `loom.agent_events`; a sync turn's own row, `worker.knowledge_source_sync.turn`, is
not one of them). Before each document the pass reads the namespace's spend: one
whose spend on these calls in the last 24 hours reached
`LOOM_KNOWLEDGE_SOURCE_SYNC_CAP_SHARE` (default 0.25) of its daily cost cap, or the whole
cap, is left for a later pass; a cap that cannot be read counts as reached. An org whose
model calls are switched off, a namespace whose calls the inference gateway refuses or
asks to wait, for an embedding too (left for the time the gateway names), and every org
while the switch cannot be read are left the same way, with no try counted. A deployment
with no usable model mines nothing. A source left for a later pass shows why in
`extract_error`: `over_cap`, `switched_off`, `switch_unread`, `no_model`, `held`,
`held:<code>` or `pass_bound` (the pass had no time or document left for it).

Each decision's writes run whole with their audit row: a pass cancelled mid-write
finishes the write it is in, and shutdown waits for it. Before each write the run checks
that its pass is not stopped and that it still holds the source's lease; when either
ends, it stops there, keeps what it wrote, retires nothing, and the document is mined
again on a later pass.

A document whose extraction fails stays pending for three tries on the same revision,
then is counted `unextracted` and left until the sync writes it again. The reasons:
`not_run` (it could not run on the document, such as one with no chunks for the current
embedding model), `refused` (a read or a write it needed was refused for a reason of the
moment, such as a busy key, or failed) and `failed:<error>`. A write refused for a
reason every run would meet (a blacklisted decision, a pinned peer it contradicts, a
body the op does not take) is not a failure: the document is mined with its other
decisions. A document's model reads stop 30 seconds before the pass's deadline, with
nothing written (`out_of_time`), and it goes first among its source's documents on the
next pass; one that runs out of time with three quarters of a pass's read time or more
is given up on at once (`too_large_for_pass`): the worker does not mine a document that
large, and `loom decisions extract` runs it with no deadline. A document is not started
with less than a minute of read time left. A document retired, or held by another writer
since, is not mined.

A source's `sync` in `list` and `inspect` shows what its last turn did:

| Field                              | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `requested_at`                     | A `sync_now` request no turn has finished yet; empty again once a turn finished it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `last_synced_at`                   | When the last turn ended.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `status`                           | `ok`, `rate_limited` (the next pass retries), `credential_invalid` (the stored key no longer opens or is refused: rotate it), `credential_revoked` (a Slack token refused as revoked for a day: see [when the token is revoked](../guides/slack-channels.md#when-the-token-is-revoked)), `upstream_budget_unavailable` (the [upstream budget](../architecture/upstream-budgets.md) store did not answer, so nothing was sent; the next pass retries), `credential_unavailable` (the deployment's [sealing root](../architecture/security.md#the-sealing-root) is not available, so nothing was read; the next pass retries), `upstream_disabled` (the upstream's admin turned its API off: no turn runs until an admin updates the source, asks for a sync, or a check or scheduled probe of the upstream's API passes; `disabled` names what to do, [an upstream that turned its API off](../architecture/failure-and-recovery.md#source-freshness-and-an-upstream-that-turned-its-api-off)) or `failed`; empty before any turn, or after a check or probe released the source until its next turn; a source assigned to a worker subject has [its own statuses](#a-source-assigned-to-a-worker-subject). |
| `disabled`                         | With `status` `upstream_disabled`: `reason`, the code the upstream answered (`accessnotconfigured`, say); `action`, what an admin of the upstream does; and `at`, when Loom recorded the answer. Null otherwise.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `probe`                            | The source's last probe: a passing check that released it from `upstream_disabled`, or a [scheduled probe](../architecture/failure-and-recovery.md#scheduled-probes) while its last turn failed or its upstream API is turned off. Its `status` (`ok`, `failed`, `timeout`, `unconfigured` or `skipped`), `at`, `failures` (the failed and timed-out probes since the last passing probe or turn that ended ok) and `reason`, a fixed code (`credential_invalid`, `credential_refused`, `unreachable`, `unknown_user`, `upstream_disabled`, `timeout`, `rate_limited`, `budget_unavailable` or `kind_unsupported`; empty for a passing probe and for a code this server does not know). Null before one, and for a source not shown to every reader of its namespace (mirrored, connected, crawl or a worker's).                                                                                                                                                                                                                                                                                                                                                                                           |
| `health`                           | `list` only: how current the source's copies are, by the rule a read's coverage uses: `current`, `behind`, `not_syncing`, `paused` (its admin paused it, or, for a namespace admin, its upstream budget is paused) or `unknown`. Null in `inspect`, and for a source not shown to every reader of its namespace (mirrored, connected, crawl or a worker's).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `last_success_age_s`               | `list` only: seconds since the source's last successful turn, or since it was registered when none has succeeded, so a failing source's age keeps growing. Null when no time is known, and where `health` is null.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `lag_bound_s`                      | `list` only: the age its copies may reach before the source stops reading `current`. Null when its admin paused it or it reads `unknown`, and where `health` is null.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `documents_seen`                   | Files (or a project's documents, pages, or recordings) the turn listed.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `changed`, `removed`               | Documents it wrote and retired.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `unconverted`, `skipped`           | Files it did not write: the store gave no https link, no extractor, refused or too large, a recording with no transcript yet, or given up after three passes on the same revision; another writer's document at the address.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `unconverted_reasons`              | Why, by count: `no_address` (the store gave no https link), `no_extractor`, `too_large`, `http_<status>`, `unreachable`, `no_text`, `child_http_403`, `extraction_failed:<code>`, `extractor_unavailable`, `fetch_failed:<error>`, `write_refused:<code>`, `write_failed:<error>`, `no_transcript` (a recording with no finished transcript), `transcript_off_host`, `transcription_failed:<code>` (an audio or video item whose transcription failed with that code); for a project's documents also `not_found`, `graphql_<type>` and `no_document` or `no_data` (the answer lacked the document, or any data).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `pending_transcription`            | A `recording` or `gdrive` source that transcribes: audio and video items whose transcription job is open, counted at the end of each turn from the source's jobs, so an item queued by an earlier turn counts until its job ends; absent for every other source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `transcription_codes`              | A source whose copies live in its namespace's mirror: which of `pending_transcription`, `transcription_failed:<code>` and, for a source that transcribes, `no_extractor` its last turn saw, without counts; absent for every other source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `too_large`                        | Files given up on for their size: past `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES`, a spreadsheet whose export passes 10 MiB, or a document or spreadsheet whose export the store refuses for size. Each is tried again as any file given up is.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `comments_cut`                     | `gdrive` with `include_comments`: files the turn wrote with only their first 500 comments.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `comments_unread`                  | `gdrive` with `include_comments`: files the turn wrote without their comments, which the store refused or failed to list; each gets them at its next change.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `skipped_blocks`                   | `notion`: blocks the pages the turn wrote left out, summed by block type (`child_database`, `file`, `pdf`, ...); a page's own count is its copy's `skipped_blocks` metadata.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `links_written`                    | Link rows the turn's writes stored: new links, and links whose relation, attributes, validity or authority changed. An unchanged item writes none.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `links_retracted`                  | Links it tombstoned: no longer stated by their item, or their item was deleted or retired.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `links_invalid`                    | Links it did not store because an attribute, an address or the validity was not of its declared type, or their asserter was outside the writer's classes or of no known kind.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `links_capped`                     | Links it did not store because their item already holds `LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX` links; strong links are kept first.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `links_refused`                    | Links the namespace's [relation registry](../architecture/links.md#relation-registry) refused, by reason: `relation_unknown`, `relation_retired`, `endpoint_type`, `self_link`, `derived_relation` (a [derived rule](#derived-links)'s name, under which no link is stored), `relation_reserved` (a decision relation, which only decision lineage writes). `loom knowledge source list` prints a source's link counts on stderr when any is not zero.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `block_issues`                     | Machine blocks the last turn's derives ignored, the last 20: each item's `address`, the `block` rule and the `reason` (`block_malformed`, `block_missing_required`, `block_invalid_enum`, `block_untrusted`). See [machine blocks](../guides/source-profiles.md#machine-blocks).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `rolling_since`, `rederived_total` | `gdrive`: when the source's rolling window began to apply ("" for a source that is not rolling, and until every Loom process keeps the window), and the copies derived again before their window ended since then ([rolling Drive sources](#rolling-drive-sources)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `rederive_queued`                  | `gdrive`: the audio and video copies handed to transcription again before their window ended, since the source began rolling; each job writes its copy when it runs ([transcribed audio and video](#transcribed-audio-and-video)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `max_derived_age_s`                | `gdrive`, a shared source in its namespace only: the age in seconds of the oldest copy within its window, as the governance pass last read it; a copy derived before the source began rolling is not counted. 0 with none, for a source that is not rolling, and for every other source.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `purged_unrederived`               | `gdrive`, a shared source in its namespace only, 0 for every other: the live copies the governance pass removed at their window less 24 hours, none derived again, since the source began rolling ([rolling Drive sources](#rolling-drive-sources)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `checks_held`                      | Files a [required regression suite](regression-suites.md#a-document) holds, the first 20: each `source_uri` with the suite, its revision, what its results say and the `content_sha256` to record results for. A held file is not fetched again until the suite passes that hash or stops covering the address, or the file changes. A token narrowed to a user or session reads no state and no counts. Empty when none is held.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `checks_held_total`                | How many files a required suite holds, those past the first 20 included.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `error`                            | What failed and its HTTP status (`listing: http_500`), never the store's response text; for a turn that did not fail, what it noted: why it is incomplete (`pass bound reached`, `listing: incomplete search`, `listing: an item listed nothing`), an item or file it could not read (`item 2: http_404`), or the new files it held back at the bound (`too_many_documents: 3 new files past 500000`). The dashboard reads a turn that ended `ok` with a note here and no `cut_reason` as "Synced with a note".                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `cut_reason`                       | Which bound cut the last turn short: `documents` (the turn's document bound), `time` (the pass's time bound), `rate_limited` (the store's rate limit), `reader_bound` (a listing its reader ended at a cap) or `absence_check` (an assigned source's turn ran out of time while it checked which copies its full listing no longer names); empty when the turn ran to its end, and for a source whose copies are in a mirror. The dashboard reads a turn that ended `ok` with a reason as "Incomplete", and its tip says what stopped the turn and when it goes on ([which bound cut a turn](../architecture/document-sources.md#which-bound-cut-a-turn)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `pending_extract`                  | Documents whose stored revision is not yet mined for decisions, as of the last pass.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `last_extracted_at`                | When the last mining turn ended.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `extracted`                        | Documents that turn mined, each with or without a decision.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `flagged_pinned`                   | Decision rows it tagged `source-changed` rather than rewriting them: frozen (pinned, attested, edited, restored) or with a recorded outcome.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `unextracted`                      | Documents it gave up on: three failed tries, or too large for a pass.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `extract_error`                    | Why an extraction failed in the last mining turn (`not_run`, `refused`, `out_of_time`, `too_large_for_pass`, `failed:<error>`), or why documents wait (`over_cap`, `switched_off`, `switch_unread`, `no_model`, `held`, `held:<code>`, `pass_bound`).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

From the command line, `loom knowledge source list --namespace <namespace>` prints the
op's answer as JSON on stdout and, for each source that holds files, these lines on
stderr:

```text
decks: 5 file(s) held by a required regression suite
  drive/refunds.md  51c0a7e2…  suite finance revision 3  missing
  drive/tax.md  a7d3091f…  suite finance revision 3  failed
  and 3 more
record passing results for a hash with: loom call knowledge.suites.submit_results --namespace <namespace> --data @results.json (source_uri, content_sha256); the next sync writes the file
```

Each listed file has its address, its `content_sha256`, the suite and the state of its
results; a token narrowed to a user or session is printed no state. The operator's
`loom knowledge sync` sums `checks_held_total` over the sources its pass synced in its
summary ("4 held by a required suite"), so the two commands count the same files, and
names that command on the next line. Results release a held file,
a retry does not: an administrator of the namespace records passing results for its
`content_sha256` with `knowledge.suites.submit_results` (`source_uri` and the hash:
[recording results](regression-suites.md#record-results-from-a-runner)), and the
source's next sync writes it.

### Creation date and author

A document a source of a native kind (`gdrive`, `github`, `linear`, `notion`,
`recording`, `slack`) writes carries in its `metadata` what the store says of the item
itself, each key only when the store names it:

| Key                 | Value                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `source_created_at` | When the item was created at the store, in UTC: a file's `createdTime` (a Drive Meet export's too, which takes its meeting's start only when the listing names none), a page's `created_time`, a project document's `createdAt`, a GitHub issue's `created_at`, a recorded meeting's start, a Slack thread's parent message (kept or cut by retention) or a channel-day's first message. Never the epoch, and never a time with no offset. |
| `source_author`     | Who created it, as the store names them: a file's first owner, a project document's creator, a GitHub issue's author by login, a thread's starter (an app's label for a message an app posted). Never an email address: a name holding one is left out. At most 256 characters. A page, a channel-day and a meeting transcript have none: a page listing names its creator by id alone.                                                    |
| `source_item_type`  | `slack_thread`, `slack_channel_day`, `meeting_transcript` or `issue_thread`; for a page, `meeting_transcript` when it holds a meeting block, else `other_document`; none for a file or a project document.                                                                                                                                                                                                                                 |

They are `source_*` keys, so on a synced document they stay the sync's. On a meeting or a
chat, the author stays only while their turns or their participant entry do: when a
[person's erasure](memory/retention-and-erasure.md#a-persons-words-and-items-across-sources)
or a chat source's retention takes them out of the text, `source_author` goes with them;
a hold keeps them.

`kind_options` on `knowledge.source.add` and `knowledge.source.update` sets a shared
native source's options: `author_tags`; on `gdrive`, `include_comments`; and on `github`,
`private_repositories_attested`, which only a person sends. `author_tags`
records whether the source's documents are to be tagged `author:<name>` from their
`source_author`: `true` covers
every document item type of the source, `false` none, and unset the kind's default,
which covers none for every kind but `github`, whose issue threads it covers. Loom
stores the choice and answers it on `inspect` and
`list`, and the source's copies of the item types it covers carry `author:<name>`; a
changed choice retags the copies already stored within the next governance passes, or a
mirrored source's at its next sync turns. Only a source added with a shared credential,
of a native kind and not filled by a worker, takes `kind_options`; any other source, a
key its kind does not take, or a value of the wrong type is refused with `BAD_CONFIG`
and reason `kind_options`. On `update`, an option sent `null` or not sent keeps what is
stored, so an option once set is changed, never unset; an update that sends only
`kind_options` is applied as a switch is. `list`, `inspect`, `add` and `update` answer
`kind_options`, each option as stored and `null` where the kind's default applies, and
`author_tag_types`, the document item types the choice covers, to a caller shown the
source's items; both are `null` for a source that takes no options and for any other
caller.

From the command line, `loom knowledge source add` and `update` take
`--kind-option author_tags=true`, typed as `loom call` types a field (`author_tags:=true`
sends the JSON value); the dashboard's Add a source and Edit items have an **Author tags**
choice. During a rolling upgrade a call that sends `kind_options` answers 503
`OVERLOADED` (`reason: "rollout_incomplete"`, `retry_after_s` 30) until every Loom
process runs the build that keeps them
([rolling upgrades](../architecture/rolling-upgrades.md), rule 518).

`include_comments` (default `false`) ends each file's copy with a `# Comments` section,
beside the file's own top-level sections: one list item per comment, oldest first, with
its author's display name, its time and its text (up to 4,000 characters), and its replies
indented under it. Deleted comments and replies are left out, no author's email address is
read, and a comment line that would start or underline a heading is escaped. At most 500
comments are kept: a file with more ends the section with a line saying more are not shown
and counts in `sync.comments_cut`. Comments are read with the file, so a change to the
option or a new comment reaches a file's copy at its next write, once the file itself
changes. A file whose comments the store refuses or fails to answer is written without
them and counted in `sync.comments_unread`; a rate limit on them makes the turn wait like
any other. A meeting transcript export carries no comments. From the command line it is
`--kind-option include_comments=true`; the dashboard's Add a source and Edit items have a
**Comments** checkbox for a shared Drive source. During a rolling upgrade a call that
sends it answers 503 `OVERLOADED` until every Loom process runs the build that reads
comments (rule 526).

#### Rolling Drive sources

A Drive source is rolling: the sync worker derives each copy of a file again before it
is `rolling_days` days old, its window (28 by default, 2 to 30; a longer window is
refused with `BAD_CONFIG` naming the 30-day limit). It fetches the file again, converts
and embeds it with no stored vector reused, writes it as a new version and purges the
versions below it; an audio or video file's transcript is handed to transcription again
instead ([transcribed audio and video](#transcribed-audio-and-video)).
`rolling_rederive: false` turns that off (strict mode). A copy that
is not derived again by its window less 24 hours, in strict mode or because its fetch
failed, is removed for privacy then by the governance pass, with cause
`rolling_expired`, and purged before the window ends; so are a retired copy and an older
version past that age, and the copies a removed Drive source left. The next sync that
reaches the file writes it again, except in strict mode, which waits for the file to
change. A legal hold keeps what it covers, with a `deferred` record. Each copy carries
`source_terms: rolling` and `derived_at` in its metadata; `sync.rederived_total` counts
the copies derived again, `sync.purged_unrederived` those removed with none derived
again, and `sync.max_derived_age_s` is the age of the oldest copy within its window. A
shared source in its namespace shows the three; a connected, crawl or mirrored source
shows none. A rolling source is never mined for decisions: `mine_decisions: true` is
refused for one, an add that sends none stores false, and `loom decisions extract`
refuses a copy of one. The
decisions mined from it before its window are purged early in the window, except one a
person stood behind. A `memory.ask` over a Drive passage is never answered from the
response cache and stores no precedent, and the curator drafts no answer from a Drive
copy. A connected or crawl Drive source takes the defaults, 28 days with re-derivation
on, and no `kind_options`. From the command line it is
`loom knowledge source update --rolling-days N` and
`--kind-option rolling_rederive=false`; the dashboard's Edit items has **Rolling window
(days)** and **Re-derive copies within the window** for a shared Drive source, and a
source's details show the window, the re-derived count and the copy age. During a
rolling upgrade a call that sends either option answers 503 `OVERLOADED` until every Loom
process runs the build that keeps the window, and the clock and the removal start then
(rules 610 and 616). How the clock works:
[rolling sources](../architecture/source-governance.md#rolling-sources).

### Source failures and the worker's health

A failed turn belongs to its source: its `status` and `error` here, and, for a source
every reader of its namespace sees, the org's failing sources an org admin reads in
[`ops.incidents`](../operations/monitoring.md#opsincidents)' `sources`. It counts toward
the worker's failure streak only as part of an outage of most orgs:

- A leg of a pass (the sync turns, the mining, the retirement of removed sources) fails
  the pass when most of the orgs it serves had most of their units fail: sources, or
  for the mining the documents it tried. The worker's status row then reads
  `SourcesFailed`, with an error that names the leg, such as
  `sync: failed for most sources in 3 of 4 orgs (most often failed)`.
- The sync turns serve the orgs with a source the pass syncs, and the mining the orgs
  with a source whose turn ran in the pass, each with those it ran for. An org a leg had
  nothing to do for, or that the pass bound left for the next pass, has not failed.
- The retirement serves only the orgs whose removed sources it retired: nothing a
  tenant does fails a retirement, which deletes Loom's own copies with no credential, so
  one org's failing retirement fails the pass when it fails for most of the orgs it
  retired for, as when that org is the only one retiring.
- So what most orgs' sources rely on counts: the store, a provider most of them use, the
  model, or the deployment's secret, when it no longer opens the stored credentials. So
  does a failure of most of an org's sources, or of the documents it tried, where that
  org is the only one the pass serves: it holds every source the pass syncs, or every
  other org's turns were refused. So does the failing retirement above. Otherwise one
  org's failing sources, however many they are, never degrade the worker or
  `ops.incidents` for the other orgs, and neither does an outage of a provider no more
  than half the orgs use.
- A source another copy holds counts neither way, and so does one a workers pod leaves
  because another turned it within half the sync interval, one whose upstream another
  copy's turn held after the pass read the source, or one whose turn found the
  namespace's sources lease busy past its wait at its start: each pod judges the turns it
  ran, so an outage that fails every turn fails the pass on each pod that ran one.
- A credential the provider refuses (`credential_invalid`) on a namespace's source is
  its org's to rotate, so the turn is left out. An org whose every turn was refused
  counts only in a leg that ran for it, such as mining the documents it stored before,
  so dormant orgs never hide an outage of the active ones. A refusal every org's
  credentials share, such as a provider refusing every token exchange of a host whose
  clock is off, is not counted either.
- A copied source whose owner disconnected the worker account it reads through fails
  each turn `owner_unavailable` until it is removed. The disconnect is the owner's own
  act, so that turn is left out the same way.
- A folder or shared drive the account no longer sees ends its turn `failed`, as a
  provider's error does, and counts: Loom asking for an item by a wrong id gets the same
  answer. The cost: a lost folder fails every turn of its source until it is shared
  again or the source is removed, so on a deployment where, in most orgs, most sources
  each lost a folder or shared drive, at once or one by one, the sync leg fails every
  pass.
- The mining leg is judged from two documents tried in the pass, or from one source that
  failed whole: its documents unread, its record unwritten, or its mining raised. The
  only document a pass tries failing to mine is that document's. An org with nothing to
  mine has not failed, nor has one whose documents the pass's document bound
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`, which the pass's retirement of
  removed sources spends first) left waiting. So a model outage is not counted while the pass
  tries documents for no more than half the orgs it serves: while no more than half
  have changed documents, while one org's backlog takes the bound and leaves the others
  waiting, and always when the pass serves at least twice as many orgs as the bound.
- A pass that runs any mirrored turn is private: the worker's streak stays as it was,
  and a pass with a failed leg reads `SYNC_FAILED` in its status row. A pass that runs
  none counts as any other: a mirrored turn starts only in the first quarter of
  `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` (a third of the time the pass starts
  sources in), so a pass whose earlier steps take that long runs none.

Counted or not, a source whose last sync turn failed shows in its `status`, one every
reader of its namespace sees also in its org's `ops.incidents` `sources` (a mirrored or
a person's connected source never does), a Slack source whose followed channel waits for
its notice past `knowledge_source_pending_notice_incident_days` shows there apart from the
failing ones (`notice_waiting`), and a document that failed to mine shows in
its source's `extract_error`. A removed source whose documents could not be retired shows
in the server's log, and `add` with its name answers `SOURCE_DELETE_PENDING` until its
documents are retired; the next pass tries again.

The sooner retry of a pass with a failed leg (`LOOM_WORKER_PARTIAL_RETRY_S`) follows the
same count: where the sync interval is longer than that setting, a pass that counted no
failure waits the whole interval, so the worker tries a failing source that is not part
of an outage again at its next pass on the interval.

### Every source's health

An org or platform admin reads the state of every source of the org in one place:
`knowledge.source.list_org` answers a page of the document sources (`rows: "synced"`) or
of the live registrations (`rows: "live"`), by namespace and name. It reads the namespaces
the caller's org-wide reach admits: a restricted namespace only with a grant on it, no
mirror, and no namespace that is retired or being erased. A token of org `*` or of another
org, a token with per-namespace roles and a delegated token are refused with
`AUTH_INSUFFICIENT`, as is a namespace admin, who reads their own namespaces' sources with
`knowledge.source.list`.

A document source's row holds:

- `kind`, `mcp` for a source worker's registration.
- `state`: `current`, `behind`, `not_syncing`, `paused` or `unknown`, judged by the rule a
  read's coverage and the source's card use, with `last_synced_at`, when its last sync turn
  ended, and `lag_bound_s`, the age its copies may reach before the source reads as behind.
  A row that shows its `rate` also reads `paused` while that budget is paused, which only
  this list shows as a state: coverage never reads the budget, and the card shows the
  pause only in its `rate`.
- `detail`: its last turn's error as the namespace's readers are shown it, empty for a
  source whose details they are not shown.
- `rate`: its upstream budget, as [a source's upstream rate](#a-sources-upstream-rate)
  describes it, shown only where the caller administers the namespace: elsewhere it is
  null, as `knowledge.source.list` shows a namespace's readers no rate. A connected
  source's budget belongs to its owner's account, so its `rate` is null too.
- `can_retry`: whether the caller administers the row's namespace.
- `last_success_age_s`: seconds since the source's last successful turn, or since it was
  registered when none has succeeded, so a failing source's age keeps growing against its
  `lag_bound_s`; null when no time is known.
- `probe`: its last probe (`status`, `at`, `failures`, `reason`), as `knowledge.source.list`
  shows it; null before one and for a source not shown to every reader of its namespace
  (mirrored, connected, crawl or a worker's).
- `first_full_at` and `last_full_at`, `progress` and `last_good_pass`: when its first and
  its last complete listing ended, how far its current listing has come and its last good
  passes, the figures the source's `knowledge.source.list` entry answers the same caller
  ([Coverage: passes and backfill progress](#coverage-passes-and-backfill-progress)). The
  times are empty, and `last_good_pass` is `[]`, for a source whose `sync` that entry does
  not show the caller; a source whose counts not every reader of its namespace sees
  answers `progress` scope `admitted` to anyone but a platform admin whose request is not
  narrowed to an audience. A page reads the pass records of the rows it keeps, once for
  each of their namespaces.

Each page also carries `sync_concurrency`, the sync turns each process that runs them
runs at once (`LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY`), as the answering server reads it.

A live row holds the registration's `engine`, its breaker (`closed`, `open` or
`half_open`) and `opened_at`, its legs of the last 24 hours by outcome (`<state>` or
`<state>:<reason>`) and `org_cap`, the live legs the org may run at once across the
deployment (`live_legs_in_flight_per_org`), of which each process takes a share. A
registration is listed when it ran a leg in the last 24 hours or its breaker changed in the
last 7 days; `live.source.list` lists every registration of a namespace. A source removed
and added again under its name shows the new registration's breaker and outcomes alone, as
`live.source.list` shows them, and a removed source shows no row. No row counts the legs in
flight, since each process holds its own count.

A page holds `page_size` rows, at most 200, and `next` is the call that reads the next one.
Its cursor reads back only for the same org, `rows` and filters: another org's, the other
table's or one read under other filters answers `VALIDATION_ERROR`. The scope is applied
again on every page.

Two filters narrow the synced rows: `states`, the states to list, and `kinds`, the kinds
as rows name them (`mcp` for a worker's registration), at most 16; `rows: "live"` takes
neither. A state is judged after the read, so a filtered call reads a bounded number of
pages of sources: its page may hold fewer rows than `page_size`, or none, and still carry
`next`, which a caller follows to read on until `next` is null. The first page of synced
rows (no `cursor`) also answers `totals`: `sources`, the active sources of the caller's
scope, and `failing`, those of them shown to every reader of their namespace whose last
turn failed. The totals count every page and ignore the filters, but never a namespace the
caller's reach leaves out, so a restricted namespace enters them only with a grant on it.
Later pages answer `totals` null, and so does a first page whose totals cannot be read,
with `degraded` naming `totals_unread`. When the budgets cannot be read, every `rate` is
null, and `degraded` names `rate_unread` when a row of the page would have shown one; when
the pass records cannot be read, each row's `progress` keeps what its sync state holds,
without `rate_per_hour`, its `last_good_pass` is `[]` and `degraded` names
`passes_unread`; when the live rows cannot be read, the page holds none and `degraded`
names `live_unread`. A failed read of the sync states fails the call.

In the dashboard, Health → Sources (`/admin/health?tab=sources`) shows both tables, a page
at a time, and reads the page shown again every 30 seconds. Each row shows its last error
under its state, the first 120 characters with the rest behind **Show all**, its success
age against its bound ("2h 0m / 3h 0m"), its failed items by class, its last probe with
why it failed and when, **First complete**, when its first complete listing ended ("—"
until its first complete listing, and for a source whose sync you are not shown), and
**Progress**, its current listing in the words the Library's Progress column gives a
listing; an open breaker shows the failing outcome it most likely opened on. The first
page's totals ("7 sources · 2 failing") stay above the synced table while paging. The
**State** filter lists the sources of one state from the first page; a page that matched
none says so, and while `next` is set **Next** reads on. A namespace admin's tab reads the
namespaces they administer five at a time with `knowledge.source.list` and
`live.source.list`, refreshes the first five, and totals the rows it loaded. Those lists
carry each source's kind, last sync, last error, rate, failed items, probe, first complete
listing and progress, its state, success age and bound when it is shown to every reader of
the namespace, and each live source's engine, breaker and outcomes, up to 1,000 a
namespace.

### A recording source

A `recording` source reads the store's transcripts. With `transcribe: true` a meeting that
still has none two days after it is transcribed from its audio
([below](#transcribed-audio-and-video)); otherwise nothing in Loom transcribes it. The
store's listing does not say whether a recording has a transcript, so
each recording not stored yet costs one check. A recording without a finished transcript is
counted `unconverted` under `no_transcript`, not as an error: until two days after the
meeting it is checked again whenever a listing has it, at none of the pass bound, so
its transcript is written once the store has one; after that it is given up on, like a
refused file, and checked once more on each periodic full listing and on a full sync
request. A transcript whose download link is not on the store's own hosts is given up
on under `transcript_off_host`, and the token is never sent there. A link that answers a
redirect to another of the store's hosts is read there once, without the token; a redirect
off the store's hosts, and a second redirect to another address, leaves the transcript
unread until a later pass.

| `provider` | `ids`               | Credential                                                                                                                                                                                                                                 | A recording                                                                                                                                                                  |
| ---------- | ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `zoom`     | numeric meeting ids | A server-to-server app's JSON (`account_id`, `client_id`, `client_secret`), with read-only scopes only: the meeting and recording scopes (`meeting:read…`, `cloud_recording:read…`), and for a whole account `user:read:list_users:admin`. | One ended instance of a meeting; every `TRANSCRIPT` file (WebVTT) of its cloud recording, or without one its meeting transcript, downloaded from the store's own hosts only. |

The transcript becomes one `# mm:ss–mm:ss: <first words>` section per five minutes of
the meeting, timed from the recording's start, so a chunk and its citation name the
minute; inside a section each speaker turn is a paragraph `<speaker>: <text>`. Beside
that unchanged text the write stores the transcript's turn map: each turn's speaker, its
start and end in the recording, its UTC time when the recording's start is known, and
its paragraph's char range ([discussion contract](../architecture/discussion-contract.md)).
A meeting stopped and started again has one transcript file per recording: every file
is read, in the order the recordings started, and written as one document on the first
file's timeline, while each turn's offset counts from the start of its own file and
names that file (`recording_file`), and no speaker turn runs across two files. When a
file cannot be read within the download bound, or does not say when its recording
started, the document holds the first file alone, and the pass counts the instance in
`transcript_files_skipped`.
The document's address is the store's API address of the recording, its title the
meeting's topic and start (`Weekly sync · 2026-11-03 14:00 UTC`, or
`Meeting <meeting id> <start time>` when the store names no topic), its
`ingested_format` `transcript`, its source date the meeting's start, and its revision
the instance's start: a stored transcript is not fetched again, so it keeps the title it
was written with. `knowledge.list` answers a transcript's `topic` beside its title, and
the Documents page shows it in front of a title written before topics. An incremental listing reaches two days behind the stamp, since the store
finishes a transcript some time after the meeting; the periodic full listing finds a
later one. A full listing (and probe) reads the instances that started in the last 30
days, so the old instances of a long recurring meeting cost no check; documents written
from older instances stay. A meeting the account no longer sees, or may not read, ends
the sync pass `failed` with its status (`meeting <id>: http_404` or `http_403`) and retires
nothing, while the other ids' recordings are written. A probe of such an id fails: `add`
and `rotate` answer `SOURCE_UNREACHABLE` naming it, and `check` answers
`reachable: false` with that summary.

**People to read.** A `config.scope` of `users` reads every finished transcript of named
people, not of named meetings. Every recording option goes in `config`, none in
`kind_options`:

```json
{
  "provider": "zoom",
  "scope": "users",
  "users": ["ada@example.com", "grace@example.com"],
  "exclude_users": ["notetaker@example.com"],
  "backfill_days": 90,
  "participants_notified": true
}
```

- `users`: up to 500 store user ids or emails. `exclude_users`: up to 500 left out of the
  walk, each matching a user named the same way, and never every user `users` names.
  `backfill_days`: how many days back the source reads, 1 to 3,650, default 30. The
  stored config lists the people sorted and each once, so the same people sent in another
  order change nothing. An `ids` scope (the default, `{"provider": "zoom", "ids": [...]}`)
  reads its last 30 days and takes none of these keys.
- **Who sees the people.** `knowledge.source.list` and `inspect` answer `users`,
  `exclude_users` and `audience_groups` only to an administrator of the namespace; every
  other reader gets the rest of the config, and the number of people read as
  `users_total` in the sync block.
- **The notice.** Such a source copies the meetings of the people it names, so an add,
  and an update that reads more people, takes an exclusion back or reads more days,
  needs `participants_notified: true`, a person's statement that those people were told.
  Without it the op answers `BAD_CONFIG` reason `notice_required` with the notice in
  `detail.notice`; a dry run answers it in `notice`. The audit row keeps the statement
  and the notice's SHA-256, and `users`, `exclude_users` and `audience_groups` only as a
  count and a digest. Over MCP the statement is refused: a person gives it.
- **During an upgrade** such a config is written only once every Loom process runs a
  build that reads it; until then `add` and `update` answer `OVERLOADED` reason
  `rollout_incomplete` with `retry_after_s` 30.
- `knowledge.source.update` replaces the stored config with `config`, checked as an add
  checks one and probed first; a changed config lists every window again at the next
  sync. A source of another kind refuses `config`.

**A whole account.** A `config.scope` of `account` reads every active user of the store
account but those `exclude_users` names, by store user id or email. It must name who
reads its copies in `config.audience`, or the add answers `BAD_CONFIG` reason
`audience_required`:

```json
{
  "provider": "zoom",
  "scope": "account",
  "exclude_users": ["notetaker@example.com"],
  "audience": "participants",
  "audience_groups": ["leads@example.com"],
  "participants_notified": true
}
```

- **What it needs.** Listing the account's users needs `user:read:list_users:admin` (or
  `user:read:admin`). A credential without it is refused `BAD_CONFIG` reason
  `users_scope_required`, naming the scope, at add, at an update of the config and at a
  rotation, and `check` answers it as unreachable. A turn whose credential lost it ends
  `credential_invalid` with the same sentence, before it lists anything.
- **The bound.** An account with more active users than
  `LOOM_KNOWLEDGE_RECORDING_ACCOUNT_MAX_USERS` (10,000 by default) is refused
  `BAD_CONFIG` reason `too_many_users` at add and at an update of the config, `check`
  answers it as unreachable, and a scheduled probe records it `failed` with the reason
  `unreachable`. A turn of such an account ends `too_many_users` before it lists, writes
  or retires anything, and keeps its place; a namespace-audience source then reads
  `not_syncing` in search coverage and in `health`. Name the people with `scope: users`
  instead, or ask a platform admin to raise the bound.
- **What it costs.** The add and the check read the token, one page of the account's
  users, whose total is the count, and the newest month of the first user read; the dry
  run's `users` may then count an excluded person past that first page, and
  `users_estimated: true` says so ("about"). A store that answers no total is walked
  page after page, which for a large account can pass the probe's bound and answer "the
  source did not answer within" it. Each turn reads every page of the account's users
  (300 a page), then one listing per user and window, as a users scope does.
- **The audience.** `namespace` lets every reader of the namespace read every copy.
  `participants` keeps each meeting's copy for its attendees alone: its host and each
  participant the store gives an email for. Any scope takes an audience, `namespace` by
  default; only an account scope must name one. A participants audience needs the
  `meeting:read:list_past_participants:admin` scope (`participants_scope_required`
  otherwise, at add, at an update of its config and at a rotation of its credential)
  and mirrored sources on with sign-in required (`mirrored_sources_off` otherwise). Its
  copies live in the namespace's [mirror](../architecture/document-sources.md#the-mirror),
  each stored at its address followed by `#<source id>`, so two such sources keep their
  own copy of a meeting, each read by its own audience. A meeting whose participants the
  store does not answer, such as one past the store's report window, gets a list of its
  host and the source's groups alone: the host is the user a scope found the meeting
  for, while an `ids` scope looks up no host, so its copy is read by nobody. The turn
  counts such copies in `participants_unknown`, kept with its other counts under the
  mirror, since a namespace reader is shown no count of copies they may not read. An
  `ids` scope lists the instances started since its last complete listing, as a
  namespace-audience one does. A person the attribution opt-out covers leaves the
  transcript's turn map, while their email stays on the copy's access list: the list
  says who may read the copy, not who is named in it. A meeting's summary
  (`summaries: true`) takes its transcript's list, at its summary address followed by
  the same suffix.
- **Groups.** A participants audience takes up to 20 `audience_groups`, given as group
  emails, which go on each copy's list; a change to them reaches every stored copy at
  the next turn that opens the meeting store. Loom cannot tell a group's email from a
  person's, so the groups are shown and audited as the people are. The meeting store
  reports no group membership and Loom reads none for the source, so a group admits
  nobody: `access_rule` answers the limit `groups_not_expanded` for a source that names
  groups, and the notice says the groups' members read a copy only once Loom holds their
  membership.
- **The listing.** A copy's emails are its meeting's attendees, read when the copy is
  written, and its groups are the source's: every turn that opens the meeting store on
  the source's credential first brings each stored copy's groups to the source's, so a
  group removed on update leaves every list, then records the source's listing, even
  when the store's rate limit cuts the turn short. Only a turn after a change to the
  groups reads the stored lists, until one turn has written every list; the turns after
  it record the listing alone. A turn whose credential the store refuses, or whose
  account is over the user bound, records none, and neither does one that leaves a list
  unwritten or finds a write not yet published, which its error says. Once the listing is
  older than `LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS` the copies are served to no one
  until a turn records it again.
- **What a participants audience takes.** Exclusion rules, document rules and legal holds
  apply to it. Retention, following the store's deletions and recording links do not,
  since its copies are not the namespace's: an add or update that asks for retention or
  recording links on, and `knowledge.source.set_retention` (its `start_store_check`
  included), are refused `not_governable` with the sentence the add form shows.
  Its copies are never mined for decisions. The audience cannot change once the source
  is added (`audience_change`): remove the source and add it again with the other
  audience, and the new source writes every meeting again.
- `knowledge.source.list` and `inspect` show every reader of the namespace a
  participants-audience source's progress (`window_phase`, `days_listed`, the users
  walked and when a window last advanced), never its counts of copies or its errors.

The source lists in windows of at most 30 days, newest first: each window for every person
before the next older one, so the newest meetings of everyone come first. It records where
it is after each person's window, at most every 30 seconds and at each window's end, and
the next turn goes on from there after a rate limit or a pass that ran out of time. Once
the first full listing is done, each listing reaches from two days before the start of the
last one that finished to the day it starts, and lists 50 people before it writes their
meetings, so a pass that runs out of time keeps what the batches before it wrote. A full
listing walks every window again once `LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS`
has passed since the last one ended, however many turns that one took. A full sync request
starts one at the next turn. One made while a full listing runs lets that listing finish,
and the next full listing starts from the newest window when it ends; more requests made
meanwhile wait for that same listing, so requests never keep a listing from its oldest
windows. A person the store answers as unknown is counted in `users_not_found`; their
stored copies stay, and they are asked about again at the next full listing. A page token
the store answers as expired starts that person's window again, up to three times, after
which the turn ends `page_token_expired`. Every recording source on the same store account
and app shares one [upstream budget](../architecture/upstream-budgets.md).

`knowledge.source.list` and `inspect` answer the progress in the sync block:
`window_phase` (`backfill` until the first full listing is done, then `full` or
`incremental`), `days_listed` of `days_total`, `users_walked` of `users_total`,
`window_end`, `window_advanced_at` (when a window was last listed to its end; the alert
[`LoomRecordingDiscoveryStalled`](../operations/alerts.md#loomrecordingdiscoverystalled)
reads it), `page_token_expired` and `users_not_found`. The probe looks up the first 20
people the source reads, exclusions skipped, and lists the newest month of the first
person: `documents` counts that month and `users` how many people the source reads. For a
person the store does not know, an add or an update refuses `BAD_CONFIG` reason
`unknown_user` with `detail.index`, the person's position in `config.users` as sent, and
a check answers `reachable: false` with that refusal, by the position as stored. A
rotation goes on: the walk counts such a person, so one who left the store account never
holds back the credential that replaces a revoked one.

A recording copy is created at the meeting's start and last changed when its transcript
was finished. A search with `since` or `until` and no `date` compares each
document's own kind of date: a meeting's start for a recording copy, the last change for
every other document; `date: "modified"` compares the last change of every document, and
`date: "created"` when each was created at its source. The Library's **Dates by** control
offers the same three as Default, Modified and Created.

```bash
loom knowledge source add --namespace eng --name team-calls --config team.json \
  --credential-file zoom.json --participants-notified
```

Without `--participants-notified`, or with `--dry-run`, the command prints the notice to
give and the command that adds the source with the flag, and writes nothing.
`update --config FILE` replaces the config the same way.

**Meeting transcripts, summaries and transcription.** Three more `config` options apply to
every scope:

- `transcripts`: `all` (the default) or `cloud`. With `all`, a meeting that has no cloud
  transcript file is read from the store's meeting transcript, made without a cloud
  recording. Its copy's revision is the meeting's start followed by `#meeting`, so a cloud
  transcript listed later replaces it at the same address; an `ids` source reads such a
  copy again only on a full listing. A meeting transcript the store is still making waits
  like a cloud one, until two days after the meeting, and so does one the store says it
  will never make while the meeting's cloud recording is still processing; one it will
  never make for a meeting with no cloud recording, or has deleted, is given up at once;
  while the source follows the store, one it has deleted also takes the stored copy and
  its summary ([following Zoom's deletions](#following-zooms-deletions)). With `cloud`, no
  meeting transcript is asked for. The credential needs
  `cloud_recording:read:meeting_transcript:admin` (or the scope without `:admin`);
  without it such a meeting is counted `no_transcript`.
- `summaries`: `true` copies the store's summary of each meeting whose transcript is
  stored, at the transcript's address with its last segment `meeting_summary` in place of
  `recordings`. A summary is machine-authored (`author_kind` `bot`), of class `derived`,
  and `derived_from` its transcript at the revision it was read after, and it is sent
  again once the transcript has another revision (a cloud transcript that replaces a
  meeting transcript, for instance); it is never mined for decisions, and it retires with
  its transcript: a privacy removal, a rule or retention takes both, and a summary whose
  transcript is gone, such as one a person deleted, is retired by the next full turn of a
  source that holds a summary, or within an hour by another turn of a source with
  summaries on. A new summary takes room under the source's document bound and the org's
  documents limit as a new transcript does, and waits unread past either. Judging a
  meeting's summary costs one document of the sync pass's bound: a stored transcript's
  summary waits for a later turn once the pass is spent. A meeting whose summary the
  store does not have or the secret policy refuses, or that is withheld (below), is
  judged once in each full listing, and again when its transcript or the summaries
  listing's change time for it moves. The credential needs `meeting:read:summary:admin`,
  and a source read by scope also `meeting:read:list_summaries:admin` (or the scopes
  without `:admin`); without them no summary is asked for. With them a scope's walk lists
  each person's summaries beside their recordings, one more request for each person's
  window, and a meeting only the summaries name is read from its meeting transcript when
  `transcripts` is `all` and the credential holds its scope; a person's recordings
  listing that names the same meeting later in the turn reads it again from its cloud
  transcript. A summaries listing the store refuses leaves the turn incomplete and keeps
  the person's recordings. Turning summaries on for a source read by scope needs a new
  notice. `false` (the default) asks the store for no summary.
- `transcribe`: `true` transcribes a meeting that has no transcript two days after it
  from its cloud recording's audio (an `M4A` file, else the `MP4`), by the deployment's
  speech-to-text service, and writes the transcript as the meeting's copy; `false` (the
  default) leaves such a meeting counted `no_transcript`. Turning it on for a source read
  by scope needs a new notice, which then says that meetings with no transcript are
  transcribed. A meeting with no cloud recording has no audio, and stays counted
  `no_transcript`.

The namespace's [attribution opt-out](namespaces-and-sharing.md#attribution-opt-out)
applies to a meeting transcript as to every recording copy: an opted-out person's turns
read `Participant` and their name and email leave the turn map. A meeting that names an
opted-out person has no summary copied, counted `summary_withheld`, since a summary is free
text. A summary written before the person joined the list keeps its text; exclude its
address with `knowledge.source.exclude` to retire it, and the meeting's summary is withheld
from then on.

A [speaker erasure](memory/retention-and-erasure.md#a-persons-words-and-items-across-sources)
keeps the person's turns out of every later transcript of the namespace, and a summary
retells them, so a meeting whose speakers, participants or topic name the person has no
summary copied either, counted `summary_withheld`, and its stored summary is retired. A
stored transcript names the person no more, so its meeting is judged by the turns the
erasure left as `[A turn was removed]` and by the participants the store gives for it then.
A summary stored before the erasure rewrote its transcript is retired when the person
spoke in the meeting, and otherwise judged with the store's participants at the next full
listing. The source's next full turn finds every such summary; with summaries on, another
turn looks at most once an hour and judges up to 100 of them a look, the latest rewrites
first, so an erasure that rewrote more transcripts of one source takes an hour for each
further 100 unless a full turn comes first. One whose meeting names the person nowhere
Loom can read (a person who never spoke, and no participant scope) stays; exclude its
address to retire it.

Probe, check, list and inspect answer `missing_scopes`, one `{feature, scope}` entry for
each option the credential cannot serve (`meeting_transcripts` or `summaries`), beside the
participant scope in `missing_scope`. The sync block counts the last turn's
`summaries_written`, `summary_gone` (no summary at the store; a stored copy stays),
`summary_withheld`, `no_transcript` and `pending_transcription`. During an upgrade a config
that sends any of these options with a value other than its default is written only once
every Loom process reads it (`rollout_incomplete`, as above), and no meeting transcript or
summary is read while an older process runs.

#### Transcribed audio and video

A recording source with `transcribe: true`, and a Drive source whose `include` names
`audio` or `video`, hand each such item to the deployment's transcriber as an
[ingestion job](../architecture/document-sources.md#source-media-jobs). The item counts
in `pending_transcription` until its job ends, and the turn goes on; the job streams the
media from the store's own HTTPS hosts with the source's credential, through a fresh
download address read when it runs, and never stores a byte of it. The transcript is
written as the source's copy at the item's address, a machine-authored document whose
metadata names the transcriber (`transcribed_by`) and what the transcript lost
(`extraction_coverage`). A recording's machine copy has the revision
`stt:<meeting start>` and no summary beside it. A store transcript that arrives later
replaces it: a cloud transcript file as soon as a listing of people's meetings shows it,
and a meeting transcript, or any transcript of a source of meeting ids, at the next full
listing. A Drive file's copy keeps the file's revision, so a changed file is transcribed
again. A source that [follows Zoom's deletions](#following-zooms-deletions) keeps a
machine copy while Zoom still holds the recording's audio, video or transcript file.

- **Without a transcriber** for the format, the item is counted `no_extractor` and nothing
  is fetched. A recording or Drive file whose listed size is over
  `LOOM_KNOWLEDGE_STT_MAX_MEDIA_BYTES` is given up `too_large` with no job; a job whose
  download runs past it fails `too_large`.
- **No job for a copy the source would refuse.** A meeting that a title or participant
  [exclusion rule](#exclusion-rules) keeps out is skipped before any job, as a written
  meeting is before its transcript is downloaded; its participants are read for this only
  when a participant rule needs them. A meeting whose copy holds the store's own
  transcript keeps it and queues no job, and so does an item whose last job found the
  store's transcript written first (`superseded`).
- **A failed job** gives the item up on its revision, counted
  `transcription_failed:<code>` (`source_gone`, `source_changed`, `credential_invalid`,
  `too_large`, `no_speech` and the other codes of the
  [audio and video uploads](#audio-and-video-uploads)). A later revision is transcribed
  again: a Drive file changed during its job (`source_changed`) is queued at its new
  revision at the next listing, while a meeting's revision is its start, which does not
  move. At the same revision, `too_long` and `too_large` are tried again once the
  operator raises that bound; `no_speech`, `corrupt`, `format_mismatch`, `secret_refused`
  and `write_refused` never are; any other code, a meeting's `source_changed` included,
  is tried again at a full listing 24 hours after its job ended. Ended jobs expire, while
  the source's sync state keeps the code the item was given up with: a code never tried
  again keeps it given up with no job, and any other, `too_long` and `too_large`
  whatever the bound, is queued again at the next full listing once its job expired.
- **Held by a required suite.** A copy whose text a
  [required regression suite](../architecture/regression-suites.md#every-write-of-a-document)
  holds ends its job `checks_required`. The next listing that names the item (for an
  unchanged item, the next full listing) records it in `sync.checks_held` with the
  `content_sha256` results are recorded under, as a turn records any file the suite
  holds, and no job is queued for it while it is held. The held transcript is not kept
  and no op serves it: once the suite releases the item, it is transcribed again, and a
  transcriber can give other text for the same media, which the suite holds under a new
  hash. Results recorded for the listed hash release the item only when it transcribes
  to the same text, so in practice a held transcript is released when the suite stops
  covering its address.
- **Waits.** A job waits while the store's rate limit holds (`rate_limited`), a sync turn
  of the source holds its lease, the source is paused or held by its [environment
  tier](../architecture/security.md#environment-tiers), or the source's governance gate
  cannot decide yet (`source_busy`), and spends no attempt; a paused or held source's job
  reads no media and writes no copy. The gate and the org's room are asked before the
  stored transcript is read and before any request to the store; a `source_busy` wait
  starts at a minute and doubles while the source stays busy, to an hour.
- **Turned off.** A job whose source no longer transcribes its media (`transcribe` off,
  or its kind removed from a Drive `include`) ends at its next run with nothing fetched
  or written.
- **Mirrored sources.** A job of a source whose copies live in a mirror runs in the mirror
  and is never listed in the namespace. Its namespace row answers `transcription_codes`,
  which of `pending_transcription`, `no_extractor` and `transcription_failed:<code>` the
  last turn saw, without counts.
- **Credentials.** A Drive source through a shared service account or a connected account
  is transcribed; a crawl source's media is given up as
  `transcription_failed:unsupported_source`, since its job cannot open the credential.
- **Rolling Drive sources.** A transcript is derived again before its window ends like
  any copy of a [rolling Drive source](#rolling-drive-sources): the turn that finds it due
  queues a new job at the file's same revision, counted in `sync.rederive_queued`, and the
  job writes the new copy when it runs. A job that the namespace's daily audio quota
  (`LOOM_KNOWLEDGE_STT_DAILY_AUDIO_SECONDS`) holds past the copy's window less 24 hours
  leaves the copy to be removed with cause `rolling_expired`; the job writes it again when
  it runs. While the job waits, a turn that lists only changed files spends none of its
  lookups on the copy. In strict mode a transcript is not transcribed again: it is
  removed at its window less 24 hours, and the file is transcribed again only once it
  changes.
- **What transcribing takes.** A dry run of `knowledge.source.add` and a
  `knowledge.source.check` of a source that transcribes answer `transcription`: the hours
  of audio and video one window transcribes (`audio_hours_per_window` over `window_days`,
  a Drive source's rolling window and 30 days for a recording source), the namespace's
  daily quota in hours and whether it keeps up (`fits`), the hours of the first sync of a
  Drive source or of a recording source's first backfill over its `backfill_days`
  (`backfill_hours`), the days that takes at the quota (`backfill_days_at_quota`, null at
  a quota of 0), and on a priced remote route their cost at
  `LOOM_KNOWLEDGE_STT_PRICE_PER_MINUTE_USD`. `route` says where the media goes: `local`,
  `remote`, `unpriced` (a remote route with no price, whose jobs end `stt_unpriced`),
  `none` (no route takes it, or not every Loom process transcribes a source's media yet)
  or `unread` (the route's capabilities, or the deployment's processes, could not be
  read). The count runs within what is left of the probe's time bound and starts from
  what the probe read. A Drive file counts its video length, else its size at 128 kbit/s
  (`estimated`); a file the source's retention or an exclusion rule keeps out of its
  turns counts nothing (a dry run of the add judges by the retention and rules it sets),
  and so does a file or meeting larger than `LOOM_KNOWLEDGE_STT_MAX_MEDIA_BYTES` or
  longer than the lower of `LOOM_KNOWLEDGE_STT_MAX_MEDIA_SECONDS` and its route's
  `max_media_seconds` (the setting alone when the route was not read), which no job
  transcribes. A recording source read by scope counts each meeting without a finished
  transcript in the newest month of up to 20 people of its scope, the first of them as
  the probe listed it, and scales their hours to every person it reads; one with an id
  list counts each instance its probe listed, read one at a time. A rolling Drive source
  transcribes each file each time its copy is derived again:
  `LOOM_KNOWLEDGE_SOURCE_ROLLING_MARGIN_HOURS` before the window ends, and never before
  half of the window less 24 hours. A 28-day window at the default 48 hours counts each
  file 28/26 times; a 2-day window, transcribed every 12 hours, 4 times. A job the quota
  holds waits until the copy is its window less 24 hours old, so `fits` is true when the
  quota transcribes every file within that span; the window then transcribes no more than
  the quota does in it, which bounds its `audio_hours_per_window` and cost. A recording
  source keeping the store's own meeting transcripts (`transcripts: all`, with the
  credential's scope for them) answers `meeting_transcripts: true`: a counted meeting the
  store has a meeting transcript for is written from that transcript and not transcribed,
  so its hours are at most the figure ("at most"). A count stopped at 2,000 files or
  meetings, by the time bound or a rate limit, by a search or listing the store did not
  finish, or at a recursive folder's subfolders, which it does not walk, answers
  `cut: true`, its hours a floor ("at least"); so does a file or meeting the store gives
  neither a length nor a size for, which counts as none, and a recording scope none of
  whose people were read. A recording scope's hours scaled from the people read answer
  `estimated: true` and never `cut`, whatever stopped the listings: the people not read
  may hold more or less than those read. Like lengths estimated from file size, they are
  an estimate ("about"), not a floor, and a recording source keeping the store's meeting
  transcripts whose hours are estimated says "about" too. A recording source's window and
  backfill are projected from the newest window read, and "at least", "about" and "at
  most" qualify that projection. A Drive source whose copies are not derived again
  (strict mode, or a source that is not rolling) transcribes each file once, as it is new
  or changed: its `audio_hours_per_window` and `window_days` are null, `fits` is true,
  and only the first sync is projected. A read that fails otherwise answers no
  `transcription` and `transcription_unread: true`; the dry run or check answers as it
  would without it. A connected source answers none.
  `loom knowledge source add --dry-run` prints it as sentences on standard error after
  the answer, `loom knowledge source check` after its text, and the dashboard under the
  check's result, a quota the window passes as a warning.

`knowledge.get` answers a transcript's `discussion`: its precision, participants and
recording files, and with `include_turns: true` a page of at most 200 turns and a
`next_turns_cursor` to read the next. Each turn's `char_start` and `char_end` count the
whole text the read serves (the answer's `content` when the reply budget does not cut
it), so the slice between them is the turn's text as served, without the
[hidden passages](#hidden-text) the read leaves out. In the Python SDK it is
`agent.knowledge.get(uri, include_turns=True)`; `loom docs cat --turns <address>`
prints each turn's speaker, offset, UTC time and text; the Documents page's preview lists the
turns above the extracted text.

**Transcripts stored before turn maps.** A transcript an older build stored has no turn
map. The `discussion_turn_backfill` worker, on with the sync, reads each such Zoom
transcript from the store once more, up to 20 a source every 10 minutes, and stores its
map only when the transcript renders to the stored text exactly (or, for one written from
its first file alone, when that file does): its text, title, metadata, chunks and the
decisions citing it never change. A transcript Zoom no longer has keeps its five-minute
sections as its only times (`time_precision: "section"`), and so does one whose read
failed on five passes. A refused read (403, 400 or 422) counts one try and stops the
source's rereads until the next pass, so a credential that lost its recording scope,
which every recording refuses, loses nothing for many passes (with 30 transcripts
waiting, none reads `section` before the 121st pass, about 20 hours): rotate it. A Drive
source's Meet exports get their time markers from their stored text, with no request to
Google. `knowledge.source.inspect` answers the progress in `time_precision_counts`
(`turn`, `marker`, `section`, and `pending` for a transcript not reached yet) and each
listed document's `time_precision` and `item_time`; `loom knowledge source inspect`
prints them, and the source's details in the dashboard show a **Turn times** line. A
mirrored source answers no counts.

A credential whose token answer holds any scope that is not `<resource>:read…`, or
names no scope, is refused: `add` and `rotate` answer `CREDENTIAL_REFUSED`, `check`
answers `reachable: false` with that summary, and a turn ends `credential_invalid`, so a
stored credential can never change the store.

With a scope that reads past meetings' participants
(`meeting:read:list_past_participants:admin`, `meeting:read:list_past_participants`,
`meeting:read:admin` or `meeting:read`), each new instance stores who joined it: each
person's name and email once, up to 1,000. `check`, `list` and `inspect` answer
`participants: "available"`; without the scope they answer `"unavailable"` with the
scope in `missing_scope`, the transcript is written with no participants, and nothing
else changes. A meeting whose participants the store refuses
is written without them; one whose participants the store does not answer waits for a
later pass (`participants_unreadable`) and is never written as having none. After three
passes without an answer it is given up, and read again after the next completed full
listing or a full sync request. A rate limit ends the turn, and so does a refused
credential. A reader of the namespace sees the participants' names; their emails go to
its admins only ([discussion contract](../architecture/discussion-contract.md)).

**Recording links.** A source's `recording_links` switch decides whether a citation of
its transcripts carries the meeting's Zoom share link: the share page's address with
no passcode, so a person needs the meeting's passcode or a Zoom sign-in to play it,
and an agent may paste the link into its answer. The switch is off by default on
`knowledge.source.add` (the dashboard's form turns it on) and set with
`recording_links: true`. `knowledge.source.update` turns it on with
`confirm` equal to the source's name, and without it answers `CONFIRM_REQUIRED` with
the number of transcripts in `detail.transcripts`; turning it off needs no confirm.
Links appear over the next sync passes, which add each stored meeting's link. Turning
them off stops serving them on the next read, and the next pass removes the stored
links. While the source's controls cannot be read, no link is served. While links are
off, the Documents page says so on the transcript's row and in its turn list. The SDK CLI's
`loom sources links --name NAME --on|--off` sets it; `loom sources show` prints it.

A recording no longer listed is never retired, unless follow-the-store is on: then Loom
asks Zoom about each stored transcript and removes those Zoom deleted
([below](#following-zooms-deletions)). Zoom lists only recent meetings, so absence from a
listing is not deletion. Without it, a recording's document goes with
`remove(delete_documents=true)` or `knowledge.delete`; while the store still lists it, a
full listing writes it again. At `LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS` a source holds
back every new recording until the setting is raised or some of its documents are
deleted. A recording source's [retention](#retention-of-a-source) counts from each
meeting's start: a transcript past it is deleted for good, and a listing that still has
the recording never fetches it again.

Speaker names are text of the transcript like any other, under the same rules as every
document: the document is written as the sync worker with `user_id` `-`, so a
namespace's erasure removes it and an erasure scoped to one user does not; a speaker's
words are removed with `knowledge.delete` of the document (and at the store, or the next
full listing writes them again). Decision records mined from a transcript
(by the sync's [mining](#mining-decisions), or `loom decisions extract`) can
name or paraphrase a speaker too; deleting the transcript leaves them, and
`memory.delete` of each decision's row (which retires its record) or the
namespace's erasure removes them.

`loom knowledge sync --org O --namespace NS [--source NAME] [--full]` runs
one such pass over one namespace's sources now, in-process, and leaves a manual
`knowledge_source_sync` row in `loom.worker_status`. `--full` records a full sync
request, as `sync_now(full=true)` does; run again while that request is unfinished, it
goes on with it, so repeated runs work through a large folder rather than starting
over.

#### Following Zoom's deletions

Zoom deletes cloud recordings after the account's retention period. A namespace admin can
have Loom delete its copies of those too, with the decisions mined only from them:
**Delete transcripts Zoom has deleted** in **Privacy and retention…**, or `follow_store:
true` on `knowledge.source.set_retention`. Other kinds take no switch: a document deleted
in Google Drive, Notion, Linear, Slack or GitHub is always removed.

Turning it on takes two steps. First a store check asks Zoom about each transcript the
source holds, one request per transcript, and changes nothing: `start_store_check: true`,
sent alone, or **Check Zoom now**. The `knowledge_store_check` worker runs it whether or
not anyone watches, in up to 6 hours for 10,000 transcripts. A transcript counts as
deleted only on Zoom's word: Zoom marks the recording's transcript files deleted, or
answers that the recording or its transcript file is gone while the meeting's series is
still visible to the source's credential, or, for a source that reads people's meetings,
while Zoom still knows the person it was listed for. A refused request, a rate limit, a
server error, an answer Zoom's API reference does not define for the recording, a meeting
the credential no longer sees or a person Zoom no longer knows is no evidence, and the
transcript stays; the server logs the answers the reference does not define, counted for
each source by status and code: its first at once, then at most once a minute, and the
rest as each slice of its check or sweep ends. A meeting transcript made without a cloud
recording is asked about as one: Zoom answering that it deleted it or holds it in the
trash is enough, and any other answer about it is no evidence. A transcript Loom made
from a recording's audio or video is asked about by that recording: it counts as deleted
when Zoom answers that the recording is gone or holds no audio, video or transcript file,
under the same visibility terms as a cloud transcript, or marks those files deleted, which
counts at once. A meeting's summary is not asked about: it goes with its transcript.

`store_check` on `knowledge.source.list`, `inspect` and the `set_retention` answer
carries the check's state, for namespace admins only:

| State     | Meaning                                                                                                                                      |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `none`    | no check yet                                                                                                                                 |
| `running` | `checked` of `total` transcripts asked so far                                                                                                |
| `done`    | finished: Zoom no longer has `missing_at_store` of them; turning on deletion from it is possible until `usable_until`, 7 days after it ended |
| `failed`  | stopped, with `error`, such as "Zoom refused the credential: rotate it."                                                                     |
| `stale`   | done more than 7 days ago; check again                                                                                                       |

Second, from a done check, turning it on is previewed and confirmed like a retention
change: the dry run counts the transcripts the check found missing, the confirm takes the
source's name and the hash, and the deletion waits the pending hour. With nothing missing
it is on at once. While it is on, Loom asks Zoom about the transcripts of the last 30 days
every day and about every stored transcript every week, and the governance pass removes
those Zoom deleted, with no further confirm. Its sync counts Zoom's word too: a meeting
whose meeting transcript Zoom answers deleted or in the trash, and, for a source that
reads people's meetings, each meeting a full listing finds in a person's trash with a
transcript file, or with the audio or video Loom transcribed it from, and in none of the
turn's listings. Loom removes such a meeting's transcript and its summary;
`sync.store_deleted` counts the meetings recorded since the last full listing began. A
meeting missing from a listing is never counted, nor is any other recording in the trash
with no transcript file, which says nothing of the meeting transcript its copy may have
been read from. A meeting a later full listing shows again with its transcript, or with
the audio or video of Loom's transcript, as after a person restores it from the trash, is
kept. Turning it off is in force at once and stops the removals not yet made, except for
held transcripts the confirmed check found: those are deleted when their hold is released.

When Zoom's deletions waiting to be removed are more than
`LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` (default 0.10) of a source's copies, Loom
removes none of them, since so many at once is more likely a fault than a cleanup.
`sync.store_deleted_held` counts them, and the source's row and **Privacy and retention…**
say so. A source of fewer than 20 copies is never held. To remove them, turn the switch
off, run a store check, then turn it on again and confirm what the check found. The check
finds a meeting transcript Zoom deleted at once, but a recording in a person's Zoom trash
only once Zoom answers it missing or marks its files deleted, which it may not do until it
deletes the recording for good, up to 30 days after it was trashed
([a recording in Zoom's trash](../architecture/source-governance.md#a-recording-in-zooms-trash)
has the answers Loom reads and the script that records Zoom's).
Until then, once the switch is on again, the next full listing finds the same meetings
in the trash, and they are held again while they are more than the share.

```bash
loom sources retention --namespace legal --name board-calls --check-store
loom sources show --namespace legal --name board-calls
loom sources retention --namespace legal --name board-calls --follow-store --dry-run
loom sources retention --namespace legal --name board-calls --follow-store \
  --confirm board-calls --preview-sha256 <the hash the dry run printed>
loom sources retention --namespace legal --name board-calls --no-follow-store
```

The switch is a retention setting: it is saved in a change of its own, and while a
retention change is pending, a change of it answers `change_pending`. A new source holds
nothing yet, so `retention.follow_store` on `knowledge.source.add` (`loom knowledge
source add --follow-store`, or the switch in the Zoom add form) is on at once. A source
that follows the store takes no check: its sweeps ask Zoom, and `start_store_check`
answers `BAD_CONFIG`. Until then the source's row shows the check while it runs, when it
is done (with **Review and turn on…**), and when it failed or went stale (with **Check
again**). The design is
[follow-the-store](../architecture/source-governance.md#follow-the-store).

A source that reads people's meetings (`config.scope: "users"`) follows the store as one
that lists meeting ids does, and an update may move a source that follows the store from
one config to the other. Its store check asks Zoom about each person a transcript was
listed for, once a slice; when Zoom knows none of the first 20 people the source reads,
the check fails: "Zoom no longer shows this source's meetings to its credential." A copy
written before the source read people's meetings is judged by its meeting, as a source of
meeting ids judges it.

### A Slack source

A `slack` source reads named public channels of one workspace through the bot token of
an internal app the operator creates for its own Loom; the [Slack channels
guide](../guides/slack-channels.md) has the app's manifest and every surface's steps.
Adding one needs the namespace's `admin` and a shared credential: the `xoxb-` bot token,
bare or as `{"bot_token": "xoxb-…"}`. Its items are channels, given as links
(`https://<workspace>.slack.com/archives/C…`) or as `{type: channel, id: C…}`, 1 to 50.
A message link is refused: link the channel. Each channel is read from the time it was
added (`read_from`, which the server stamps), and `backfill_days` (0 to 3,650, 30 by
default, changed with `knowledge.source.update`) also reads the threads started that many
days before; a thread started earlier is never read, even when people reply to it later.
A wider window needs the members told again, and one above 365 days waits for every
Loom process to know the bound (503 `OVERLOADED` until then). List and inspect answer
each channel's read floor, the oldest day Slack returned in its last full read, and the
copies Loom keeps that Slack no longer returns
([how far back each channel reads](../guides/slack-channels.md#how-far-back-each-channel-reads)).

The token is checked on every probe and every turn. It must hold `channels:history` and
`channels:read`, and may hold `users:read`, `users:read.email` and `reactions:read`; any
other scope, an app installed for a whole Enterprise org, a rotating token and a user
token are refused (`CREDENTIAL_REFUSED`, with the reason and the scope in `detail`), so
a public source's stored token can never read a private channel or a direct message, or
write. Without `users:read` or `users:read.email` the answer says so
(`participants: "unavailable"`, `missing_scope`). A check answers each channel's name and
status (`channels`): `ok`, `archived`, `not_in_channel`, `channel_private`,
`channel_external` (shared with another organisation) or `channel_not_found`. `add`, and
an update that adds channels, refuse every channel that is not `ok` with
`SOURCE_UNREACHABLE`, naming each in `detail.channels` with the app's `bot_name`, so the
caller knows whom to invite. A source that reads private channels
(`kind_options.private_channels`, on a restricted namespace where
`LOOM_KNOWLEDGE_SLACK_PRIVATE_CHANNELS_ENABLED` is on) takes the private scope set,
answers `channel_public` for a channel that is public and `not_a_channel` for a group
message, and keeps member access copies in the namespace's mirror, each readable by the
channel's current members only; member access also needs
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED`
([private channels](../guides/slack-channels.md#private-channels)).

Before a channel is read its members are told. `add` without `dry_run`, and an update
that names channels to add or widens `backfill_days`, need `members_notified: true`: the
caller's statement that they posted the notice Loom wrote in each channel. Without it the
call checks the channels, answers `BAD_CONFIG` with `reason` `members_not_notified` and
the notice in `detail.notice`, and writes nothing. A dry run, `add`, `update` and `list`
answer the notice as `notice`. It names the namespace's title and the window, and says
whether a language model reads the messages. The audit row records the statement and the
notice's SHA-256, never its text. When the namespace's title cannot be read the notice is
empty, and a confirmed call answers 503 `BACKEND_UNAVAILABLE` without writing. MCP serves
no `knowledge.source.add`, since its input can carry a credential, and refuses
`members_notified: true` on `update` with `OP_NOT_ON_MCP`, so an agent never confirms for
a person.

`add` and `update` of a `slack` source answer 503 `OVERLOADED` (`retry_after_s` 30)
until every live Loom process runs the build that knows the kind.

**Retention, rules and holds.** A Slack source takes [retention](#retention-of-a-source)
and [exclusion rules](#exclusion-rules), each checked on what Slack lists before a thread
is read. Retention counts from a thread's last message; a channel-day is kept or removed
whole, and a channel's daily read starts no earlier than the retention's cut-off. A
thread that started before the cut-off is not read; a thread Loom removed for retention
that gets a new reply is read again within one 7-day round, for 120 days after its
removal, and a thread Loom never held is not. A rule leaves the matching messages out of
a channel-day: a message Loom has not stored at once, one the stored day holds once the
rule is an hour old and can no longer be cancelled; the day is removed once every message
matches. A removal of a held document waits for the hold's end. Speaker erasure finds a
person by Slack member ID or email in each document's turn map, and replaces their
messages at every write.

**The opt-out reaction.** `optout_reaction` on `update` (an emoji name; `""` clears it)
keeps out every thread whose first message carries that reaction, from anyone, and every
unthreaded message that carries it; Loom removes the ones it holds, with their decisions,
at each channel's next read, within a day. The token needs `reactions:read`
(`BAD_CONFIG`, `reason` `scope_missing`). A new reaction needs `confirm`, the source's
name: without it the update answers `CONFIRM_REQUIRED` with the source's `documents`,
since Loom cannot count the threads that carry it before it reads Slack. The update
answers `optout_reaction`, the reaction it stored (`""` when it cleared one), or null
when the reaction was already that, and its audit row names the reaction only when it
changed. A removal a legal hold defers is cancelled if the reaction is cleared before the
hold ends, and still happens if the source was removed. Clearing it brings removed threads
back at their channel's next read. The notice names the reaction once set, and `list` and
`inspect` answer it to every reader as `optout_reaction`; Source details lists it as the
last row of **Excluded**. MCP refuses `optout_reaction` with `OP_NOT_ON_MCP`; a person sets
it in the dashboard or with the Python SDK's `loom sources optout-reaction` (with the SDK
alone, `python -m loom sources optout-reaction`).

**Documents.** A thread with replies is one document, at
`slack://<team>/<channel>/<thread ts>`, titled `#design · thread started 14:02 UTC · 3 Dec
2026`. A day's messages that started no thread are one channel-day document, at
`slack://<team>/<channel>/day/<YYYY-MM-DD>` (UTC), titled `#design · messages of 3 Dec
2026`. A title never holds message text. The text has one section per UTC day
(`# 3 Dec 2026 UTC`) and one paragraph per message, `Ana Lima (14:02 UTC): …`: a mention
reads as the member's name, a link as its label and address, a file as `[file: name]`.
After the text come the message's attachments, such as an alert's title, text and
`name: value` fields, but not a link's preview; a message with no text renders its blocks,
with lists, quotes and code kept as lines. A line the message already shows is not
repeated, and a message stops at 40,000 characters with a line that says it was cut. A
bot's message is written under the bot's name. Joins, channel events, hidden messages and
Slackbot's are left out. Each document carries a turn map (`discussion_turns`): one turn
per message with its speaker, time, permalink and author kind (`bot` for a message an
integration, app or webhook posted, else `person`; an empty string in a document written
before author kinds were kept), and the speakers with their emails when the token holds
`users:read.email`. Without `users:read` a speaker is their member id. A turn's
`char_start` and `char_end` locate its paragraph, so a search hit or a mined decision
cites the message, and the permalink opens it in Slack.

**When documents appear.** New messages and threads appear at the next sync. A reply to a
thread started more than two days ago appears at the channel's next daily read, within
about a day. A thread that keeps growing is rewritten at most once an hour. A document is
mined for decisions (origin `chat`) only once it has been quiet for six hours, so a
discussion still under way is not mined half-way.

**Following Slack.** Every turn lists today and the two UTC days before again, so a
message, thread or day of the last two days that is deleted or edited in Slack leaves
Loom or is rewritten at the next sync. Older ones follow at the channel's next daily read
(the walk), which lists every day down to the read floor. Edits of replies do not show in
a channel's history, so two rounds read the stored threads with replies again: those with
a message in the last 7 days within about 20 hours, the older ones within 7 days. A
document is removed as `store_deleted` only when Slack answers twice that it is gone. A
rewrite that drops a message purges the document's older versions within the hour, so
no older version keeps a message Slack deleted. A reply to an unthreaded message moves it
into its thread: the day is rewritten without it, or retired and purged when every
message of the day moved. An item over 5,000 messages is given up (`too_large`), as is a
day whose messages alone fill a daily read's 20 pages, so the read goes on below it.
Other given-up items are tried again at each daily read.

`knowledge.source.list` and `inspect` answer how far a source follows Slack in its
`sync` block: `slack_changes_reflected_at` (every deletion and edit history shows made
before it is reflected; it moves about once a day), `slack_reply_edits_reflected_at`
(reply edits in recent threads; usually about 20 hours behind) and
`slack_old_reply_edits_reflected_at` (reply edits in threads quiet for more than 7
days). The dashboard's Sources row warns once either of the first two is more than 26
hours old, the gauge `loom.knowledge.slack_follow_lag_seconds` reports the oldest, and
the alert [`LoomSlackFollowBehind`](../operations/alerts.md#loomslackfollowbehind) fires
past 26 hours.

**Channel statuses.** A turn checks each channel: a channel turned private
(`channel_private`), shared with another organisation (`channel_external`) or deleted
(`channel_not_found`) is stopped and never asked again, and Loom removes the documents
it read from it (cause `channel_change`, or `store_deleted` for a deleted channel), up to
500 a turn; a document under a legal hold waits for the hold's end. A channel the app
left (`not_in_channel`) is stopped too and fails the turn with `not_in_channel:
#<name>`, but nothing is removed. An `archived` channel keeps its documents and nothing
new is read. **Read again** (`read_again: [C…]` on `update`, with `members_notified: true`
as for an added channel) reads a channel that is public again, or that has the app back,
from now, with the threads of the source's `backfill_days`; the call checks the channel
first and refuses one still private, shared, deleted, archived or without the app. A
removed channel's documents are retired, restorable.

**A revoked token.** A turn whose token Slack refuses with `token_revoked`,
`account_inactive` or `team_access_not_granted` starts the clock `sync.revoked_since`;
after a day of such turns the status is `credential_revoked`, and `ops.incidents` lists
the source among the failing ones. Once the clock has run
`LOOM_KNOWLEDGE_SOURCE_REVOKED_PURGE_DAYS` (10 days by default, 1 to 14), each turn hands
the source's live copies to privacy removal with the cause `credential_revoked`, 200 at a
time under the namespace's sources lease, a held document waiting for its hold's end, and
`sync.revoked_purge_at` says when that is due. A copy the source had already retired stays
restorable until its restore window ends. The first turn that finds no live copy left
writes one `knowledge.source.copies_purged` audit row naming the source, the cause and
the documents removed and deferred. A rotation, a turn whose token passes, or a refusal
with any other word clears the clock; a turn with no answer about the token keeps it
([when the token is revoked](../guides/slack-channels.md#when-the-token-is-revoked)).

**Rate limits and bounds.** Each method draws from the source's budget at Slack's
published tier for it. A `Retry-After` ends the turn `rate_limited` and pauses the
method's budget for every process; `paused_until` is the time that method's next request
may go out. Until then a turn sends the other methods' requests and ends `rate_limited`
again at the paused method's first, which it does not send. A Slack turn's calls take at most a
quarter of the pass's 450-second start window, and each source on one app token turns
after the other, so a deployment past about 5 sources per token, or 80 in all, falls
behind ([sizing](../guides/slack-channels.md#sizing)). Documents are written as the sync
worker (`user_id` `-`), so erasing one user's data does not reach them; speaker erasure
does.

#### Channels per viewer

`knowledge.source.list`, `knowledge.source.inspect` and the channels and items an update
answers show each channel of a source that reads private channels to each caller as the
copies allow ([a private container in listings](../architecture/document-sources.md#a-private-container-in-listings)):

| Caller                                      | What it is shown of a channel                                                                                                              |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| A member one of the channel's copies admits | The channel and its item in full, with `documents`, the copies that admit it                                                               |
| A namespace admin no copy admits            | Its `id`, `name`, `status`, `follow`, `pending_since`, `confirmed_at` and `listing_state`, and the item's type and id; `documents` is null |
| A platform admin                            | Everything, with every copy counted                                                                                                        |
| Anyone else                                 | Nothing: neither the channel nor its id                                                                                                    |

A source with member access (`members`) shows each channel this way; one whose copies
every reader of the namespace reads (`namespace`) shows each reader the channels it reads,
with their counts, and a followed channel it does not read (waiting for its notice, past
the follow limit before it was read, read by an older source, or stopped) only to an
admin, by name. With sign-in off every caller is that admin, as for confirming a waiting
channel. A channel with no copy yet admits no member. `listing_state` says whether a
member-access source's access lists are current: `fresh`, `stale` (past
`knowledge_source_acl_stale_seconds`, so the copies admit nobody until the next listing)
or `unknown`. `acl_state`, to a caller shown the channel in full, says how a sync last
read the channel's members: `ok`, `unread` (the read failed) or `members_over_limit`
(more than `knowledge_source_acl_max_entries`), the last two leaving its copies admitting
nobody; an admin shown the channel by name does not get it. The counts are the
catalogue's, as its last refresh counted them; a count that cannot be read admits nobody.
The follow item's patterns and the follow block's channel names go to the admins alone. A
public source shows every channel to every reader, with `documents` counted over every
copy.

### Boards

A `github` source reads the boards an admin selects on its repository items: `boards`
lists the numbers of boards of the repository's owner, so
`{"type":"repository","owner":"acme","name":"widgets","boards":[7]}` selects board 7 of
`acme`, and two repositories of one owner that both name 7 select one board. A source
selects at most `LOOM_KNOWLEDGE_BOARDS_PER_SOURCE_MAX` (50) boards over all its items; an
add or update past it is refused with 422 `BOARDS_MAX`, naming `selected` and `limit`. An
added item replaces the held item of its repository, so a board is added with the whole
held item as `loom knowledge source list` shows it:

```bash
loom knowledge source update --namespace docs --name widgets \
  --item-json '{"type":"repository","owner":"acme","name":"widgets","pulls":true,"boards":[7]}'
```

The same item without `"pulls":true` would turn its pull requests off and retire their
documents. The update answers `boards_added` and `boards_removed`, each
`<owner>/<number>`, and its audit row names them.

The kind option `board_rules` holds up to 20 name patterns of up to 100 characters
(`*` any run, `?` one character, `[...]` one of a set, matched against the whole title
without case): `--kind-option 'board_rules:=["Roadmap *"]'`. Each open board of the
repositories' owners whose title a rule matches, and that no item selects, is proposed:
`knowledge.source.inspect` lists it in `proposed_boards` with its title, the rule and
when it was first proposed. A proposal is read from the owners' board lists, titles
only; its items are never read. Approving one is an update that adds its number to an
item of its owner. A proposal stays while its board is open and its title matches a
rule; to drop one, narrow the rule, and the next sync turn lists the owners' boards
again. Proposals take only the room selection leaves under the limit; the rest are
counted in `proposals_capped`, and an owner whose board list a turn could not read keeps
its share of that count.

Boards and board rules need the App's `organization_projects: read`. An add or update
that sets either without it is refused with 422 `BAD_CONFIG`, reason
`permission_missing`, naming `organization_projects:read`, and stores nothing; a
projects write permission is refused as any permission beyond read is. A rotate, and an
update that probes the installation, are refused the same way while the source has
either. For a stored source whose installation lost it, `knowledge.source.check` answers
`reachable: false` with the refused `permissions` line, a scheduled probe records
`failed` with reason `credential_refused`, and a sync turn reads no board and shows each
board `no_permission`; it removes nothing but the links of a board no item selects any
more.

A sync turn lists each selected board whole every 15 minutes at most, whether or not its
last listing ended, the board whose last listing started longest ago first, and the
owners' boards for proposals every hour at most and at the first turn after the rules
change; an owner whose board list fails keeps the boards it proposed. Each board item the
source stores as a document gets one strong `member_of` link from the item to the board,
`github://<owner>/projects/<n>`, whose attributes are the board's status (`status`, the
value of its Status field) and each other set value of a single select, number, date or
iteration field, keyed by the field's id (`field.<id>`), so a renamed field keeps its
key; a text field is never carried. A board's fields beyond
`LOOM_KNOWLEDGE_RELATION_ATTRIBUTES_MAX` attributes are left off. A move rewrites the
link's attributes, and an item gone from the board has its link removed, but only after
a complete listing: a listing that fails, stops at a rate limit, runs past 10,000 items
or the pass's time writes nothing and removes nothing, and an item listed but not stored
yet keeps its link. A board whose item count is past 10,000 is not read past its first
page. A board no item selects any more has its links removed at the next turn, and a
source's removal removes every board link it wrote and its boards' state. A source writes
and removes only its own links: two sources of a namespace that select one board each link
their own items, and neither's listing, deselection or removal removes the other's.

A read of a board item serves its link with the board as a node of kind `board` and state
`unresolved`, since no item is stored at the board's address. The link carries its item's
labels ([derived rows](../architecture/labels.md#derived-rows)): a relabelled item's link
is written again at the board's next listing, and an item that is a shadow or carries a
label or removals gets no link until every process runs the build that copies them. A
board selected since the last turn is listed only once the turn has stored its state, so
its deselection always finds the links to remove. A board pass that fails keeps what the
turn read of the repositories, and the turn's error names it, `boards: <error type>`.

An item the installation may not see, or one of a repository outside it, is counted
`withheld` and never fetched another way. A repository of the source counts as inside it
until its status is `withdrawn_pending`, so a turn whose read of the repository failed
keeps its items' links. A turn reads the installation's list of repositories whole once
a full interval and otherwise only until it names the source's own, so for an
installation of more than 100 repositories a turn may not know whether another is inside
it: it counts such a repository as the board's last listing did, `withheld` if that
listing counted it so and `not_indexed` otherwise. A draft is counted in `drafts`, an
issue of a repository the source does not hold, or a pull request of one whose item does
not set `pulls`, in `not_indexed`, and one listed before the source stored it in
`pending`; an archived item is not counted.
`knowledge.source.inspect` answers each selected board in `boards`, to a caller shown the
source's details: its title, status (`ok`, `pending`, `no_permission`, `no_access`,
`too_large` or `failed`), when its last complete listing started, its carried fields'
names by id, the counts, and the withheld items by repository. A board approved since
the last turn is no longer proposed. A board whose links the link writer refuses reads
`failed`, its error naming the reasons. A namespace's own `member_of` that sets any
relation field (an inverse, a direction, an authority class, endpoint types, attributes
or aliases) is served as registered, without the seed's attributes, so it must declare
`status` and `field.*` as well for board links to be written under it: one registered
with endpoint types alone fails every board with `attribute_unknown`.

In the dashboard, Edit items shows a **Boards** field on each repository: its selected
boards with their titles and statuses, the boards proposed for its owner, and **Another
board number** for a board neither lists. It also takes the **Board rules**, and lists
the **Proposed boards** with their owner, number and rule, each with **Approve**, which
adds the board to the first repository of its owner. A board of an owner with no
repository in the source cannot be approved until one is added. The source's details
show each selected board's status and counts under Coverage.

### Syncing a project's documents

A `linear` source's turn follows the rules above, with three differences. Every turn
reads each project's whole document list (ids, titles, stamps and links, 50 to a page,
every page), since a project's list is small; there is no incremental listing, and
`full` only grants given-up documents their retry. A changed document is fetched on its
own (its content is Markdown already, `ingested_format` `markdown`, with no original)
and is bounded by `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES`; its revision is its
`updatedAt` and its address its link without the query. The link carries the title, so
a renamed document is written at its new address and its old one retired.

A document is retired only when the list was read whole, every project on every page,
and the tracker, asked about that document, answers its own not-found error or reports
it trashed, archived or in none of the source's projects; an answer that only lacks the
document, or a lookup that fails, retires nothing. A project the key's account cannot
see, any other failure on a list page, an answer that carries a GraphQL error beside its
data and a page that promises another without a cursor leave the turn `failed` and
retire nothing, while the other projects' documents are still written. The API reports
most failures as GraphQL errors, often with HTTP 200 or 400, so a turn reads the errors'
type as well as the status: a `429` or an error typed `RATELIMITED` is `rate_limited`, a
`401` or an authentication error is `credential_invalid`, and either ends the turn. A
document the tracker no longer finds (`not_found`), one over the size bound and one it
refuses (`graphql_<type>` for a GraphQL error typed `FORBIDDEN`, `INVALID_INPUT`,
`FEATURE_NOT_ACCESSIBLE` or `USER_ERROR`; `http_<status>` for a `4xx` with no type)
are given up on their revision at once; any other GraphQL error, whatever its status, a
`5xx`, a timeout and an answer without the document (`no_document`) make it wait. List
pages are paced half a second apart.

### Syncing a tracker's teams

A `linear` source of `team` items, or of the one `workspace` item, reads the teams'
issues with their comments and, per item, the data sets its `include` names:

```bash
loom knowledge source add --namespace eng --name tracker --kind linear \
  --item team:ENG --item team:OPS --include issues,projects,project_updates \
  --credential-file key.txt
loom knowledge source update --namespace eng --name tracker --item team:ENG --include issues
```

- **Data sets.** `issues`, `projects`, `project_updates`, `documents` and
  `customer_requests`; an item without `include` reads all but customer requests.
  Sending a held team again with `--include` replaces its data sets. A top-level
  `include` is refused `BAD_CONFIG` (`reason: "include"`). Customer requests are offered
  and read only on a restricted namespace (`reason: "namespace_not_restricted"`
  elsewhere), and their copies are removed once the namespace is no longer restricted.
- **The credential.** A shared source only, with a read-only API key or an app's client
  credentials ([a tracker app's credentials](#a-tracker-apps-client-credentials)); a
  team's key resolves to the one team the credential sees under it. The check refuses a
  team the credential cannot see, and says how many private teams it withholds.
- **Issues.** Each issue is one document titled `<identifier> <title>`, its comments
  its turns, with `team:`, `project:`, `state:`, `label:` and `priority:` tags. A person
  is keyed by the tracker's user id, so speaker erasure finds their comments. An issue
  moved between the source's teams keeps its copy; one moved into a private team the
  source does not read is removed by the next sync when the key's account sees that
  team, and by the next full sync when the key cannot open it or the issue was deleted;
  one moved to a public team the source does not read is retired at the next full
  listing. A trashed or archived issue follows **Archived and trashed issues** below.
- **Private teams.** By default a team that is not public is withheld: its issues are
  not read, and what was read through it while it was public is removed, a held copy
  once the hold is released: its issues, and the projects, updates, documents and
  customer requests no public team of the source reaches. A team that drops out of what
  the key's account sees, and none of whose issues the key can open any more, is taken
  as private too: that is how a team made private to accounts the key's is not among
  looks. To read private teams, choose at add who reads their issues, in the dashboard or
  with the CLI. Add a source's **Private teams** choice offers **Members of each private
  team** where the source list of the namespace the source goes to offers it: where the
  deployment runs sign-in and mirrored sources, to an admin of that namespace. That holds
  on the Documents page, for the **Destination** picked, **My files** included, and in a
  repository card's Sources. The choice is not offered until the list of the place picked
  has answered, nor when that read fails. **Every reader of the namespace** comes with the
  attestation to tick, given again after another **Destination** is picked or after Add
  could not confirm who can see it. With the CLI:

  ```bash
  # Each private team's issues for that team's members (needs sign-in and mirrored sources).
  loom knowledge source add --namespace eng --name tracker --kind linear \
    --item team:ENG --item team:SEC --kind-option 'private_teams:={"access": "members"}' \
    --credential-file key.txt
  # Every reader of the namespace; the person adding it attests that they may.
  loom knowledge source add --namespace eng --name tracker --kind linear --item team:SEC \
    --kind-option 'private_teams:={"access": "namespace"}' --private-teams-attested \
    --credential-file key.txt
  ```

  With members access, each private team's issues admit the members the last sync read,
  and a team with more members than `knowledge_source_acl_max_entries`, or whose members
  could not be read, admits nobody (`acl_state`). The choice is fixed: to withdraw an
  attestation or change who reads private teams, remove the source and add a new one.
  Edit items shows the choice without a control to change it. The source's details list
  each team with its status, a private team with a lock: in full, with how its members
  were read, to its members and to a platform admin, by its name and state to a
  namespace admin.

- **Archived and trashed issues.** A trashed issue is removed at the next sync, and comes
  back if it is restored. An archived issue stays by default; `"archived": "retire"`
  removes archived issues too, and can be set on update: in the dashboard, the
  **Archived issues** choice of Add a source and Edit items, or
  `loom knowledge source update --namespace eng --name tracker --kind-option archived=retire`.
- **Deleted comments.** A deleted comment leaves its issue's copy at the next comment
  reconcile, every `knowledge_source_linear_comment_reconcile_days` (7) per team; a team
  too large for one sync resumes its reconcile where the last sync stopped.
- **Syncs.** Each turn reads what changed, newest first, and a cut turn resumes where it
  stopped; a full sync lists every id and retires what is gone. During a rolling upgrade,
  an `add` or `update` with team or workspace items answers 503 `OVERLOADED`
  (`reason: "rollout_incomplete"`) until every process runs the build that reads them
  ([rolling upgrades](../architecture/rolling-upgrades.md), rule 659).

The design is in [tracker teams and
workspaces](../architecture/document-sources.md#tracker-teams-and-workspaces).

### A tracker app's client credentials

A shared `linear` source takes, in place of an API key, the client id and secret of an app
installed with the read scope, as the JSON credential
`{"client_id": "…", "client_secret": "…"}`:

```bash
loom knowledge source add --namespace eng --name tracker --kind linear \
  --item team:ENG --credential-file app.json
loom knowledge source rotate --namespace eng --name tracker --credential-file app.json
```

- **The token.** Each process mints the app's token with the client-credentials grant
  and the `read` scope at its first request, and refuses a token that grants any other
  scope, checked at every mint. The token stays in the process's memory until a day
  before it expires (at half its life when it lives under two days) and is never stored,
  logged or returned: the sealed credential is the client id and secret. A token the
  tracker refuses is dropped and minted again at the next request; a refused mint ends
  the turn `credential_invalid`, and `check` answers it as a refused credential.
- **The dashboard.** Add a source → Linear → Credential → App client credentials takes
  the two fields; the rotate dialog takes the JSON.
- **Rolling upgrade.** An `add` or `rotate` with app credentials answers 503 `OVERLOADED`
  (`reason: "rollout_incomplete"`) until every process runs the build that reads them,
  since an older one would send the JSON as an API key; a dry run does not wait
  ([rolling upgrades](../architecture/rolling-upgrades.md), rule 661).

## Entity catalogues

An entity catalogue keeps the records of one
[entity kind](../architecture/entity-identity.md#entity-kinds-and-records) current from a
named operation of a [live source](live-queries.md). The source's spec declares it under
`catalogues`, beside its operations, so it is reviewed and approved with them: a
catalogue runs only once `live.source.approve` approved the spec that declares it, under
the registration's service identity and upstream budget.

```json
{
  "operations": [{ "id": "list_services", "...": "..." }],
  "catalogues": [
    {
      "operation": "list_services",
      "entity_kind": "service",
      "columns": {
        "key": "service_id",
        "names": ["display_name"],
        "aliases": ["former_id"],
        "match_keys": { "repository": "repo_url" },
        "attributes": { "tier": "tier" }
      },
      "partition_column": "region",
      "identity_attributes": ["tier"]
    }
  ]
}
```

| Field                 | Meaning                                                                                                            |
| --------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `operation`           | An operation of the same spec, with no `audience` and no parameter without a default. One catalogue per operation. |
| `entity_kind`         | A kind of the registration's namespace with an entity spec.                                                        |
| `columns.key`         | The column of each row's record key.                                                                               |
| `columns.names`       | The columns of its display names, at most 8.                                                                       |
| `columns.aliases`     | The columns of other keys of the same kind that lead to the record, at most 8.                                     |
| `columns.match_keys`  | The kind's match key to the column of its value, at most 8.                                                        |
| `columns.attributes`  | The identity attribute to the column of its value, at most 32.                                                     |
| `partition_column`    | The column that splits the rows into partitions, at most 1,000 over the runs; none keeps one partition.            |
| `identity_attributes` | The attributes the catalogue stores: the keys of `columns.attributes`, each an identity or context field.          |

A spec declares at most 8 catalogues. `live.source.set_spec` refuses a malformed one with the
spec's other refusals (`spec_invalid`), and then checks each one against the spec and the
namespace, answering 422 with the first problem's code as `reason`, every problem in
`problems`, and a sentence per problem that names the operation:

| `reason`                           | The catalogue                                                                                |
| ---------------------------------- | -------------------------------------------------------------------------------------------- |
| `catalogue_operation_unknown`      | names an operation the spec does not declare.                                                |
| `catalogue_operation_parameters`   | names an operation with a parameter that has no default.                                     |
| `catalogue_operation_audience`     | names an operation with an `audience`; every reader of the namespace reads its records.      |
| `catalogue_needs_service_identity` | names an operation that runs as `connected` or `obo`, by its own mode or its registration's. |
| `catalogue_kind_changed`           | names a kind other than its records' kind; declare that kind on another operation.           |
| `catalogue_kind_unknown`           | names a kind with no entity spec in the namespace.                                           |
| `catalogue_attribute_not_identity` | stores an attribute that is not one of the kind's `identity_attributes` or `context`.        |
| `catalogue_attribute_unmapped`     | lists different attributes in `identity_attributes` and `columns.attributes`.                |
| `catalogue_match_key_unknown`      | maps a match key the kind does not declare.                                                  |
| `catalogue_column_unknown`         | reads a column the operation does not declare.                                               |

The answer's `catalogue_changes` lists, per operation, a catalogue the approval would add or
remove with its whole declaration, and one it would change with the fields that differ before
and after. A spec without `catalogues` keeps the digest it had.

### A refresh

The `entity_catalog` worker checks every minute which catalogues are due: never run, declared
by a newly approved spec, or last attempted `knowledge_entity_catalog_refresh_s` (3,600) or
more ago. A catalogue whose source approved another spec since the pass read the declarations
is left to the next pass, which reads that spec's: an approval that drops the catalogue or
changes its operation withdraws the read before it runs. A run calls the operation with no
parameters, takes at most 50,000 rows and keeps only the declared columns of each: a column the
declaration does not name is never kept in the answer Loom holds, counted against its size
bound or copied. The upstream still runs the operation's own statement, so what it reads there
is that statement's to bound. A mapped operation's source worker answers first, under the
operation's own `max_rows` and `max_result_bytes` over every column it maps, so a catalogue of
a mapped operation holds at most `max_rows` records. A run builds each record with the kind's
own checks. Its records are owned by the origin `catalog:<source>/<operation>`, and are written
as the entity records write path writes any batch: a key another origin owns is refused, and an
unchanged record is left as it is. The first row of a key wins; a later one is counted as
`duplicate_key`.

A failed run is recorded with its code: more rows than the bound (`row_cap`), a read cut short
of it by a bound of the operation's own, such as a mapped operation's `max_rows`, or its rows
trimmed to its `max_result_bytes` by its source worker (`operation_cap`), an answer whose body
was past a size bound as it was read, the live answer's or a mapped operation's
`max_result_bytes` (`too_large`), more than 1,000 partitions, counting those the
[removal guard](#a-held-partition) holds (`too_many_partitions`), an upstream refusal or a row
estimate past the operation's `estimate_max_rows` (`refused`), an operation the upstream no
longer has (`not_found`), a budget refusal (`rate_limited`), no answer (`unavailable`,
`timeout`), a kind no longer registered (`kind_removed`), a kind other than the one its records
are of (`kind_changed`, which makes no call), a record past a bound (`limit`) or a write held
back by another write, a person erasure in the namespace or the rollout (`busy`). A run whose
live call failed, or did not read the whole catalogue, changes no record. The records are
written in chunks, so a write that fails part way may leave some new or changed records written
while the counts stay as they were; the next accepted run writes the rest. A failed run waits
for the next refresh like a successful one, and the second failure in a row makes the
catalogue `stale`.

A run that read the whole catalogue is a snapshot: each partition it applies is written in
full, and a record of the catalogue in that partition whose key the snapshot no longer holds
anywhere is retired. A retired record keeps resolving for
`knowledge_entity_catalog_history_days` (180) days, so an old mention still finds it, and a
key the operation returns again is live again. After that its aliases and its rows are
deleted ([retired records](../architecture/entity-identity.md#retired-records)).

A catalogue no approved spec declares any more, on two reads of the declarations a refresh
interval apart, is `removed`: its records retire at once, and are deleted once the history
window has passed. Its counts go with them, so a catalogue declared again waits for its first
run (`first_run`), whose every partition is accepted.

`live.source.list` shows each source's catalogues in `catalogues`: the operation, the kind,
the state (`awaiting_approval`, `first_run`, `fresh`, `held`, `stale` or `removed`), the record
count, the times of the last accepted run and the last run, and the failures in a row. A
namespace admin, who reads the spec waiting for approval in place of the approved one, also sees
the declared columns, each partition's count and, for a [held](#a-held-partition) one, the
baseline it is held against, its held count, when it was first held and its agreeing runs, the
last failure's code with a sentence saying what to change, and the counts of what was left out:
duplicate keys, refused records by reason and contacts kept out. No count names a value. The
dashboard's live source page shows the same, and the spec review lists the catalogue changes;
`loom live source set-spec` prints them under the operation changes. `loom live source list`
prints a line per catalogue under its source, and for an admin the last failure's sentence and
each held partition with the command that previews its confirmation.

Until every process runs the build that reads catalogues, `live.source.set_spec` with
`catalogues` answers 503 `OVERLOADED` (`reason: "rollout_incomplete"`) and no catalogue runs
([rolling upgrades](../architecture/rolling-upgrades.md), rule 863).

### A held partition

A run applies only the partitions that pass a removal guard, which compares each
partition's count with its last accepted one, its baseline:

- a partition seen for the first time, or with a baseline of 0, is accepted;
- a count of at least `knowledge_entity_catalog_partition_keep_ratio` (0.5) of the baseline,
  rounded up, is accepted and becomes the new baseline;
- any other count, a partition the run did not return included, is held: the partition's
  records stay current as they were, and the catalogue is `held`.

A spec that changes the catalogue's `partition_column` leaves every partition counted under
the earlier column unreturned, so each is held until it is confirmed and its records retire. A
partition column whose values change from run to run therefore adds held partitions until a
run fails as `too_many_partitions`.

A later run whose count of a held partition agrees with the held count, within 1% of it or one
row, counts one more agreeing run; another count replaces the held count. With
`knowledge_entity_catalog_auto_confirm_runs` above 0 (0, never), that many agreeing runs
accept the count. Otherwise a namespace admin confirms it with `live.catalogue.confirm`,
naming the source, the operation and the partition (`""` for a catalogue with no partition
column). A call without `preview_sha256` changes nothing and answers the preview: the
partition's baseline as `accepted_rows`, the held count as `proposed_rows`, an estimate of the
records the next run retires as `would_retire`, and the `preview_sha256` to send. The call
that sends it sets the baseline to the held count and asks for a refresh, whose run then
applies the partition and retires what it no longer returns. A partition that is not held, or
no longer, answers 409 `not_held`; a preview whose counts changed since answers 409
`preview_changed` with the new preview. A confirmation is audited with the admin's identity:
one whose audit row cannot be written answers 503 `BACKEND_UNAVAILABLE` and confirms nothing.
A call, the preview included, answers 503 `OVERLOADED` while a refresh writes the
catalogue's state (`retry_after_s` 5), and with `reason: "state_unreadable"` for a state row a
later build wrote. Both are `retryable`: send the same call again after `retry_after_s`.

In the dashboard, the live source page lists each held partition with its counts and a
**Confirm** that shows the preview before it confirms. A partition held for an hour fires the
`LoomCatalogueHeld` alert ([runbook](../operations/alerts.md#loomcatalogueheld)), and its
org's `ops.incidents` counts the held partitions under `sources`
([incidents](../operations/monitoring.md#opsincidents)).

### A live binding

An entity kind's spec can name the live operation that reads a record's current state, as
`live`: `registration`, a live source of the kind's namespace, `operation`, one of its
approved operations, and `key_param`, the parameter the record's key is passed as. When a
register sets or changes the binding, the operation must take that parameter as a `string` or
an `enum`, since a record's key is a string, have no other without a default and have no
`audience`, since every reader of a record is handed the binding; otherwise
`namespace.register_ontology` answers 422 `live_binding_invalid` with `field: "entity.live"`.
A register that sends the stored binding again is not checked, so a binding gone stale since,
its source removed or its operation changed, never stops an edit of the kind's other fields. A
spec sent without `live` keeps the stored binding, and `live: null` clears it. Once a kind
binds to an operation, `live.source.set_spec` and `live.source.approve` refuse a spec that
gives it an `audience` with 422 `bound_operation_audience`. A binding's register and an
approval hold one claim of the namespace across their check and their write, and a write the
server has not answered keeps it until that write can no longer land, so the two never both
pass. A read of a record carries its kind's binding as the call to make, with the record's key
as `key_param`; only a fetch with `fresh` runs it ([reading an entity](#reading-an-entity)).
The same rollout gate holds a binding until every process keeps it. Settings → Structure shows
a kind's binding in its entity kind form and leaves it out of a save, which keeps it; the
binding itself is set through `namespace.register_ontology`.

## Searching

![Find a passage on the Documents page: three passages, each cited by its document, revision and lines](../assets/screenshots/document-search.webp)

`knowledge.search` runs a vector leg and a BM25 leg per namespace, and in hybrid mode
an exact-key leg, and fuses them by weighted reciprocal rank
([fusion](#fusion-preferences-and-rewriting)):

| Field                | Default     | Effect                                                                                                                                                                                                                                           |
| -------------------- | ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `search_mode`        | `hybrid`    | `semantic` (vector only) or `lexical` (BM25 only) pins one leg.                                                                                                                                                                                  |
| `order`              | `relevance` | `recent` returns the documents that hold a word of the query, or that the filters keep when it holds none, newest first, one hit per document ([ordering by date](#ordering-by-date)).                                                           |
| `match`              | `any`       | `all` keeps only the chunks whose text or context holds every word of the query ([exact matches](#matching-every-word-or-an-exact-string)).                                                                                                      |
| `contains`           | unset       | Keep only the chunks whose text holds this exact string, in any case ([exact matches](#matching-every-word-or-an-exact-string)).                                                                                                                 |
| `contains_whole`     | `false`     | With `true`, match `contains` only as a whole identifier ([exact matches](#matching-every-word-or-an-exact-string)).                                                                                                                             |
| `lexical_weight`     | `1.0`       | The BM25 leg's weight in fusion. Lower it when the query's tokens are everywhere (paths, boilerplate).                                                                                                                                           |
| `namespace_scope`    | `all_mine`  | `this` searches only `namespace`, and for a collection the collections inside it the caller reads; `all_mine` fans out over the caller's namespaces.                                                                                             |
| `uri_prefix`         | `[]`        | Up to 8 prefixes (`docs/guides/`); a primary-key range on `loom.chunks`, not a post-filter. An assigned source's `uri_prefix` [searches that source alone](#searching-one-source-and-reading-a-copy-by-its-id).                                  |
| `tags`               | `[]`        | Keep chunks carrying any of these tags, exact case.                                                                                                                                                                                              |
| `tags_every`         | `false`     | Require every one of `tags` on the chunk's document instead of any one.                                                                                                                                                                          |
| `exclude_tags`       | `[]`        | Up to 64 tags: leave out the chunks of a document carrying any of them, exact case ([leaving tagged documents out](#leaving-tagged-documents-out-of-a-search)).                                                                                  |
| `since_seconds`      | unset       | Only chunks whose text was written in the window, whatever the source's date.                                                                                                                                                                    |
| `since`, `until`     | unset       | Only chunks of documents dated inside the range, both bounds inclusive ([filtering by date](#filtering-by-date)).                                                                                                                                |
| `date`               | `modified`  | The date `since` and `until` compare: `created` reads when the item was created at its source ([filtering by date](#filtering-by-date)).                                                                                                         |
| `sources`, `kinds`   | `[]`        | Only chunks of documents of these sources, by name, or of sources of these kinds or key kinds ([filtering by source](#filtering-by-source), [key kinds](#searching-by-key-kind)).                                                                |
| `formats`            | `[]`        | Only chunks of documents in these formats: an ingested file's `format` (`sql`, `toml`, `markdown`, ...), or `""` for every other document, a synced one included whatever `knowledge.inspect` names it (`knowledge.get` returns null for those). |
| `block_types`        | `[]`        | Only chunks of these block types (`sql_statement`, `toml_key`, `paragraph`, `mixed`, ...).                                                                                                                                                       |
| `collapse_sections`  | `true`      | One hit per (document, section); the survivor reports `siblings_folded`.                                                                                                                                                                         |
| `collapse_documents` | `false`     | One hit per document: its best-ranked passage, which adds the others to `siblings_folded` ([copies](#copies-seen-hits-and-one-hit-per-document)).                                                                                                |
| `dedupe`             | `false`     | Serve each passage once, its copies at other addresses listed in the hit's `alternates` ([copies](#copies-seen-hits-and-one-hit-per-document)).                                                                                                  |
| `exclude`            | `[]`        | Refs not to serve again, such as the `ref`s of an earlier answer ([copies](#copies-seen-hits-and-one-hit-per-document)).                                                                                                                         |
| `narrow_spans`       | `false`     | Also return the two-sentence `span` nearest the query, with its offsets and similarity.                                                                                                                                                          |
| `include_turns`      | `false`     | List every cited turn of a meeting or chat hit, up to 20, instead of the first and last ([who said a passage](#who-said-a-passage-of-a-meeting-or-chat)).                                                                                        |
| `top_k`              | `5`         | 1 to `search_top_k_max` (100 by default); a larger value is refused naming the setting.                                                                                                                                                          |
| `rerank`             | `""`        | Reranker for the fused head; `""` = the deployment default, `"none"` = off.                                                                                                                                                                      |
| `brute_force`        | `false`     | Rank this request by the exact scan of every namespace, whatever its method: slower, highest recall ([how the vector leg was ranked](#how-the-vector-leg-was-ranked)).                                                                           |
| `lifecycle`          | `include`   | How hits of archived sources and namespaces rank: `include` keeps their rank, `down_rank` lowers it by a factor, `exclude_archived` leaves them out ([archived sources](#archived-sources)).                                                     |
| `literal`            | `off`       | `auto` looks the query's identifiers up as whole identifiers and ranks a chunk holding one first ([identifiers in the query](#identifiers-in-the-query)).                                                                                        |
| `prefer`             | `[]`        | Bounded ranking preferences: `recent` ranks a newer passage higher, `current` a passage of a document neither replaced nor archived, `authoritative` one of a graded source ([preferences](#fusion-preferences-and-rewriting)).                  |
| `rewrite`            | `off`       | `on` also ranks by a model's hypothetical answer to the query, where the deployment allows it ([rewriting the query](#fusion-preferences-and-rewriting)).                                                                                        |

Each hit carries `source_uri`, `chunk_idx`, `content`, `section` (the breadcrumb as
text) and `section_path`, `similarity`, `lexical_score`, `score` (the fused rank in
hybrid mode) and, on a fan-out, the `namespace` it came from. A citation names what it
read: `revision` is the document revision the chunk was written as and `format` its
document's format. A chunk of an [ingested file](#ingesting-files) also carries its
`block_type` and its `locator` (its lines, a key path, a PDF's pages or a deck's slides,
a sheet and its rows), so a caller opens the passage in the source.

Each hit also carries its evidence fields: a stable `ref`, when its item was created
(`created_at`), its source's `authority`, how it matched (`matched_by`), where its text
sits in the document a read serves (`text_range`), what ranked it (`ranked_by`,
`rerank_score`) and the read that opens the whole document (`next`). The
[read envelope reference](../reference/read-envelope.md#evidence-fields) lists them and
when each is `null`. A hit of a copy a source wrote also names where it came from in
`synced_from` (imported copies, below).

In hybrid mode each leg ranks three times the page, and at least 20 hits. The vector
leg and the exact-key leg return their hits with their text. The BM25 leg returns keys
and scores: the text of a passage only that leg found is read once fusion has put it
on the page, so a hybrid search reads stored text for the hits it can return and not
for the whole of the BM25 leg's list
([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)). The page
and every field of its hits are the same either way.

The BM25 leg finds a word written inside a sentence of Chinese, Japanese, Thai, Lao,
Khmer or Myanmar, which put no spaces between words: the stored text and the query are
split into words with ICU's dictionaries, so `研究` finds `这项研究将在明年发表。`. Korean is
split at its spaces, so a word matches with the particle written joined to it
([the word split](../architecture/clickhouse.md#the-word-split)).

### Fusion, preferences and rewriting

A fused search scores each hit, for every leg that ranked it, `w / (k + rank)`, its rank
in that leg counted from 1: the vector, BM25, exact-key and literal legs, and the
rewrite leg when it runs. A BM25 hit with no score of its own adds nothing. `k` is
`search_fusion_rrf_k` (60) and each leg's weight `w` comes from `search_fusion_weights`,
a JSON object such as `{"lexical": 1.2}` with weights from 0 to 4; a leg it does not name
weighs 1, and a request's `lexical_weight` scales the BM25 leg's. The setting also
accepts a weight for `live`, the live sources' leg, which document search does not fuse.
Both are runtime settings, read once when a search starts: every pass of the search and
its preferences use the values read then. Under the defaults the order is the one plain
reciprocal-rank fusion gives. A change to either ships only with a `pass` from
`bench/retrieval_gate.py`, the paired nDCG@10 verdict per query class
([running the benchmarks](../benchmarks/running.md#document-search)).

`prefer` reorders the hits the legs ranked, before the reranker, and never removes one:

- `recent` is one more leg of the fusion. It adds to each hit's fused score the term a
  first-ranked hit of a leg earns (`w / (k + 1)`, with the `recency` weight), halved for
  every `search_prior_recent_half_life_days` (30) of the passage's age: the date its
  source last changed it, else when Loom wrote it. A hit with no date gets none. It is no
  filter. A ranking of one leg has no fused score to add it to, its scores being a
  similarity or a BM25 value: `search_mode: "lexical"`, and a ranking by the vector leg
  alone (`search_mode: "semantic"`, or a hybrid query with no word to rank by, when no
  exact-key, literal or rewrite leg runs beside it). Such a ranking serves `recent` off
  and names it in `applied` (`reason: "unfused"`).
- `current` adds a prior to a hit whose document no live document replaces and whose
  source and namespace are not archived. When the replaces links or the replacing
  documents cannot be read, `degraded` names `knowledge: links_unread` or
  `knowledge: replacers_unread`, and no document counts as replaced.
- `authoritative` adds a prior by the grade of the hit's source: all of it for `primary`,
  three quarters for `authoritative`, a quarter for `corroborating`, none unrated.

The two priors share a bound of `search_prior_max_boost` (0.10) times the top score among
the hits ranked, so they apply alike to a fused ranking and to one leg's: one asked alone
takes the whole bound, and both asked take half of it each, so a source's grade still
orders the current hits. A search ordered by date keeps its date order, and names
`prefer` served as none in `applied` (`reason: "order_recent"`).

`rewrite: "on"` asks the model for a short hypothetical answer to the query, embeds it
with the query and ranks it as one more vector leg, under the same filters and access
checks as the others, mirrored copies included. The leg ranks by the rewrite's vector
and measures each hit's distance from the query too, so a hit's `similarity` is its
similarity to the query whichever leg found it, and `search.query`'s `min_similarity`
reads it so. The answer is used for the request alone and never stored. A request asks
the model once: a wider page of its search reuses the rewrite its first page resolved.
It runs only where `search_rewrite_enabled` is on (off by default), on a read that may
call a model, in a search ranked by relevance with a vector leg. Otherwise the search
runs without it and `applied` names why: `setting` for the deployment's switch,
`llm_provider` under `LOOM_LLM_PROVIDER=none` or `reads_llm_free`, `reason` for
`order_recent` or `search_mode`. The leg is additive: when
the model gives no answer (`reason: "no_answer"`), the answer cannot be embedded
(`embed_failed`) or the leg's statement fails (`read_failed`), the search runs without
it. A model call that fails or outlasts `memory_search_hyde_timeout_s` gives no answer.
That call, an embedding or a statement that fails names `knowledge: rewrite_dropped` in
`degraded`, with the error; a failed statement over mirrored copies names it without
the error, since that read spans copies the caller may not see. A model that answers
with empty text is served as `no_answer` alone.

### Who said a passage of a meeting or chat

A hit of a meeting transcript or a chat carries `discussion`; any other hit carries
`null`. It names the document's kind, title and item time, the precision of its times,
the recording link and the number of recording files, and the turns the chunk covers:
the first and last, or every one up to 20 with `include_turns` (`turns_truncated` says
when there were more). `turn_count` counts them, `speakers` lists each speaker among them
in the order they first speak, and `offset_text` says where the first starts ("12:34
into the recording", "0:05 into recording 2 of 2"). Each turn's `char_start` and
`char_end` count code points of the hit's `content`. With `narrow_spans` a hit lists the
turns of its sentence window. A chunk whose metadata records no place in its document
(no `char_start`) names no turn. The hit's `locator.authors` names the author of each
passage it cites ([evidence fields](../reference/read-envelope.md#evidence-fields)).

The link a hit carries depends on its document: a meeting hit with no link of its own
takes its recording's, which opens at the recording's start (`offset_text` says where to
go); a chat hit's first cited turn has its message's `permalink`; a Meet export keeps its
Drive file's link. The item time is the meeting's start (a Meet export's last change in
Drive) or the time of the chat's last message, and it is the date the date filters and
`order: "recent"` read.

`knowledge.synthesize`'s `cited_chunks` and `knowledge.citations.check`'s `found`
answers carry the same field (with `include_turns` on both); their ranges count the
document's stored text, the `content` of a `knowledge.get` that leaves no hidden passage
out before them, and a quote check places no quote in a document with one left out.
`context.pack` lists it per line in `discussion`, and agent text prints it in each
line's bracket after `date=`:

```text
- [knowledge:team/https://api.zoom.us/v2/meetings/abc/recordings#00:00–05:12 source=knowledge date=2026-11-03 speaker=Ben,Ana at=14:12Z offset=12:34 link=https://zoom.us/rec/share/xyz] Ben: Drop the Redis session cache…
```

`speaker=` names the cited speakers, three at most; `at=` the UTC time the first cited
turn starts; `offset=` where it starts in the recording (`2/0:05` for a turn in the
second file of a meeting stopped and started); `link=` the recording, the chat message
or the document. Each is left out when unknown, and the line's legend explains only the
labels its lines carry. The Documents page's passage search shows the same speakers and times
under each hit, with the recording's link beside the row.

### How the vector leg was ranked

The vector leg ranks each namespace by its document vector search method
([document vector search method](document-vector-search.md)): a scan of the namespace's
chunks, exact or of their compressed codes first and rescored at full precision, read
from the namespace's coded copy once that is complete, the namespace's `hnsw` vector
index, or its `ivf` clusters. A namespace with no method of its own takes the documents
default, and one whose `hnsw` or `ivf` comes from that default alone is ranked by its
scan: an index or clusters are built only for a namespace an administrator set to
`hnsw` or `ivf` with `knowledge.vector_search_set`, after a dry run says what it costs.
A search reads an index when it is verified and the request is one it can answer in
full. The index proposes the nearest chunks and Loom reads those chunks from the
namespace's documents before it returns them, so a retired, deleted or moved document is
never served from the index. The answer says what ranked the leg:

| Field                  | Holds                                                                                                                                                                                                                                                                                                                                    |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `vector_methods`       | The methods that ranked the vector leg: `brute_force` (either scan, of the chunks or of a coded copy), `hnsw`, `ivf`, or more than one when the search read several namespaces. Empty when no vector leg ran (`lexical` mode, `order: recent`). `coverage.legs[].vector` names each namespace's `exact`, `codes_first`, `hnsw` or `ivf`. |
| `vector_index_skipped` | Each searched namespace this search ranked otherwise than by its method, or by brute force in place of its complete coded copy, as `{namespace, reason}`: one whose method is `hnsw` or `ivf` by its scan, or any by the exact scan under `brute_force`.                                                                                 |

`hnsw` in `vector_methods` says the vector ranking is approximate: a graph search can
miss a near chunk that the scan finds. Send `brute_force: true` for the exact ranking:
every namespace is then ranked by the exact scan, whatever its method. A request can
only ask for the more exact method. `coverage.legs[].vector` names a scan as it read:
`codes_first` reads full precision, and is named `exact`, while the codes are switched
off (`LOOM_VECTOR_SEARCH_QUANTIZED_CODES`) or the chunks table holds patch parts.

| `reason`           | The namespace was ranked by its scan because                                                                                                                                                                                                                                     | In `degraded` |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| `building`         | the index is not ready: it is being built, or built again after an erasure or a change of the embedding model                                                                                                                                                                    | no            |
| `merging`          | the index is in too many parts for this page size, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                                   | no            |
| `filtered`         | the request's filters keep too few of the namespace's rows, or their count failed; the request reads hidden chunks; a source of the namespace is withheld; the caller's reads leave rows of a clustered namespace out; or a filtered read of the index came back short           | no            |
| `permission`       | the label removals the caller does not hold leave too few of the namespace's rows, or their count failed                                                                                                                                                                         | no            |
| `page_size`        | the request asks for more rows than an index read returns (a vector leg over 125 rows)                                                                                                                                                                                           | no            |
| `version_resolved` | the request reads a past record time (`known_as_of`), which no index holds                                                                                                                                                                                                       | no            |
| `requested`        | the request sent `brute_force`, and the exact scan ranked the namespace                                                                                                                                                                                                          | no            |
| `unverified`       | nothing vouched for the index in the last ten minutes, or its state could not be read                                                                                                                                                                                            | yes           |
| `cold`             | a ClickHouse replica has not loaded the index's graphs since it started or dropped them from its cache, or a read of the index passed `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS`, after which the index is left for 30 s ([warm-up](document-vector-search.md#warm-up-after-a-restart)) | no            |
| `failed`           | a read of the index, the clusters or the coded copy failed or could not fill the page, or a read of the clusters or the copy passed its one-second limit; that read is left for 30 s                                                                                             | yes           |
| `below_min_size`   | the namespace follows the documents default, `hnsw`, and holds fewer chunks than `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`, so no graph is built for it ([document vector search method](document-vector-search.md))                                                              | no            |

A filtered search reads the index when its filters keep at least
`LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE` (0.3) of the namespace's rows, by a count that
stops at a quarter second and is kept a minute; label removals the caller does not hold
are weighed the same way, by a count of the chunk rows they leave. The index read then
asks for `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER` (10) times its candidates, at most
`LOOM_VECTOR_INDEX_CANDIDATE_CEILING` (1,000), and the filters apply to the chunks read
for them; label removals the server could not read add no candidates. A page they leave
short is read once more at the ceiling, where that stays within the rows an index read may
rescore, then ranked by the scan, named `filtered`, or `permission` when only label
removals filtered it. A filtered read the ceiling cuts, and whose page the index serves,
is named in `applied` (`field` `candidates`, the candidates it wanted and the ceiling,
`setting` `vector_index_candidate_ceiling`); one that label removals alone widen is not,
since the entry would say that a row of the namespace is hidden from the caller. Under the
share the namespace is ranked by its scan, codes first or exact as its class reads, which
returns the nearest rows its filters keep. A namespace whose method is `ivf` is scanned
under any filter, and one read through its coded copy under any filter but `shared_only`,
which the copy applies. The filters are `tags`, `exclude_tags`, `since_seconds`, `since`,
`until`, `sources`, `kinds`, `uri_prefix`, `session_ids`, `source_classes`, `formats`,
`block_types`, `match: "all"`, `contains`, `facets`, `linked_to` and `not_linked`. The
vector leg reads more rows than `top_k`: three times as many with `collapse_sections`,
`dedupe`, `collapse_documents` or `exclude`, three times that again in hybrid mode, and at
least a reranker's head, plus one row per ref `exclude` names. A hybrid search with the
default `collapse_sections` therefore passes 125 rows from a `top_k` of 14.

`unverified` and `failed` also add `knowledge: vector_index_fallback (<reason>)` to
the answer's `degraded` list: the answer is whole and exact, and slower than the index
would have made it. The other reasons are how the method works and add no note; `cold`
sets the documents leg's `coverage.legs[].tier` to `cold` instead.
[The search's read of the index](../architecture/clickhouse.md#a-search-through-the-index)
has the statements and the rule for when an index is read.

A scan ranks the copy rows of every namespace but a derived shadow and reads the chunk
row of each hit. When the copy's nearest rows are of chunks the search no longer
reads, such as those of an erasure stopped before it deleted their copy rows, the scan
ranks the copy once more, 16 times as deep; a page still short then is served short,
with `knowledge: copy_page_short` in `degraded`.

### Searching named live sources

`live_sources` on `knowledge.search` names up to three connected sources, each as
`{namespace, name}`, to search now beside the stored documents, in the order given:

```bash
loom call knowledge.search query="deploy window" \
  live_sources:='[{"namespace":"team-docs","name":"drive"},{"namespace":"team-docs","name":"wiki"}]'
```

The answer gains a `live` section. Its `results` are the sources' hits (`id`, `title`,
`url`, `provider`, an excerpt in `content`, the `source` the request named and
`source_class: "external"`, so an MCP reply fences each hit's title and excerpt as
[copied text](provenance.md#copied-text-reaching-a-model)), and Loom ingests none of
them. Only a reply cut to its budget keeps the hits it leaves out, as a short-lived live
handle that its `cut.next_live` pages
([handles from a search](live-queries.md#handles-from-a-search)). Its `sources` hold one
outcome per named source, in the
request's order: `searched` with its count of `hits`, `skipped`, `cut_off`,
`unavailable`, `rate_limited` or `not_found`, with a `reason` where one applies. A
source that had nothing reads `searched` with `hits: 0`, one that ran out of time reads
`cut_off` with `time`, and one that got no slot among the org's live legs in time reads
`skipped` with `limit` ([live broker](../architecture/live-broker.md#in-flight-shares)).
One whose [upstream budget](../architecture/upstream-budgets.md) refused the call, or
whose upstream answered with a rate limit, reads `rate_limited`, never `searched` with
no hits; the next search asks it again. A source's
namespace must be one the request reads, so name it in `namespaces` when it is not the
addressed one. The filters on stored chunks (`tags`, `exclude_tags`,
the date and time fields, `uri_prefix`, `session_ids`, `source_classes`, `formats`,
`block_types`, `match: "all"`, `contains`) are refused beside `live_sources` (422). Without `live_sources` the
answer has no `live` key. The statuses, their reasons and what a caller may learn about
a source are in [live-source search](../architecture/live-source-search.md#named-sources-on-knowledgesearch).

`loom knowledge source search` sends that request and prints the `live` section. Each
`--source` is `[<namespace>/]<name>`, split at its last `/`; a name alone is a source
of `--namespace`, and every other namespace named is read by the request. It takes at
most three sources, each once:

```bash
loom knowledge source search "deploy window" --namespace team-docs \
  --source drive --source wiki --source ops-docs/runbooks
```

```text
Deploy windows (team-docs/drive) https://drive.example.test/d/1
  Deploys run Tuesday and Thursday after 14:00 UTC.
team-docs/drive: searched, 1 hit
team-docs/wiki: skipped, 0 hits (another person's connected source)
ops-docs/runbooks: not found
```

A hit is one line, its title, its source and its link, with its excerpt under it. Then
each source has one line, in the order given, with its status, the hits the server
counted and the reason in words; `not found` says nothing else. The stored passages of
the same answer are not printed. `--top-k` defaults to 10, the most hits a live search
returns, and `--json` prints the `live` section as the server sent it. The command
exits 0 whatever the outcomes. It exits 1 with "This server does not search live sources
by name." when the answer holds no `live` section, and 1 when the call is refused: a
call that declares no session protection is refused with 409
`SESSION_PROTECTION_REQUIRED` while the session refusal holds, from the first time
`LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` is set until the latch is cleared
([the session rule](../architecture/document-sources.md#the-session-rule)), and the
command then says that a host that enforces session protection sets
`LOOM_SESSION_PROTECTION=v1`. A call at a terminal declares it.

In the dashboard, the Documents page's **Find a passage** panel lists **Live sources**: the
person's own connected sources that keep no copy, of a kind with a search of its own
(`gdrive`, `notion`, `linear`), in the place shown and the first nine other places the
search reads. Up to three can be picked, and the next **Find** names them in pick order
in its one `knowledge.search` call. Under the passages, **Live sources** shows each hit
with its source, its excerpt and a link to it at its source, then one line per source
in the same words as the command. A live hit opens no document, and the browser keeps
neither the picked sources nor the hits. A search at a record time offers no live
source.

### Matching every word or an exact string

Two fields of `knowledge.search` keep only the chunks that hold what the request names,
and a third says how the string of one of them matches. They filter every leg in every
`search_mode`, the pass over a [mirrored source's](#who-reads-a-sources-copies) copies
and a search at a record time, and they only narrow the namespaces the request reads.

- `match: "all"` keeps a chunk when its text or its context (title, description,
  breadcrumb) holds every word of the query. The default, `any`, leaves the lexical leg
  to match on one word. A word is what the lexical leg matches: a run of letters or
  digits of three bytes or more, in any case, where a run of Chinese, Japanese, Thai,
  Lao, Khmer or Myanmar text is split into the words ICU's dictionaries find
  ([the word split](../architecture/clickhouse.md#the-word-split)). A query that holds
  no word is not narrowed. A query of more than 32 words is refused with 422
  `TOO_MANY_TOKENS`: shorten it, or send `contains`.
- `contains` keeps a chunk when its text holds the string as written, in any case: 1 to
  200 characters. It finds what words split: an error code, a UUID, a hyphenated setting
  name, a quoted log line. It reads the chunk's text and not its context. A string that
  occurs nowhere answers an empty page.
- `contains_whole: true` matches the `contains` string only as a whole identifier: where
  it does not continue into an identifier character on either side. An identifier
  character is an ASCII letter, a digit, `_` or `-`, and also a `.` or `:` that a letter
  or digit follows. With it, `x-ab-12` is found in `ref x-ab-12 here`,
  `REF X-AB-12 HERE`, `see (x-ab-12) now` and `ends x-ab-12.`, and not in `x-ab-123`,
  `xx-ab-12` or `x-ab-12.5`. An end of the string that is no identifier character (a
  parenthesis, a space, a letter outside ASCII) has nothing to continue. A string that
  ends in `.` or `:` is not found where a letter or digit follows it, which makes that
  `.` or `:` an identifier character. Without `contains` the flag has no effect.

```bash
loom call knowledge.search query="quota error" contains=ERR_QUOTA_EXCEEDED
loom call knowledge.search query="replica lag alert" match=all search_mode=lexical
loom call knowledge.search query="" contains=3f2a9c1e-7b4d-4e8a-9c0f-5d6e7f8a9b0c \
  search_mode=lexical order=recent
loom call knowledge.search query="" contains=x-ab-12 contains_whole:=true \
  search_mode=lexical order=recent
```

```python
hits = await agent.knowledge.search("quota error", contains="ERR_QUOTA_EXCEEDED")
hits = await agent.knowledge.search("replica lag alert", match="all")
hits = await agent.knowledge.search("deploy", contains="x-ab-12", contains_whole=True)
```

With `contains`, a search [ordered by date](#ordering-by-date) needs no word in its
query: the string says which documents to list. A server that predates the fields names
them in `ignored_args` and answers without the filter
([rolling upgrades](../architecture/rolling-upgrades.md)); the Python client's `search`
and `search_page` raise `LoomError` on such an answer. One that orders by date refuses
such a search whose query holds no word with 422 `ORDER_RECENT_NEEDS_A_WORD`, since it
does not read `contains`. A server that predates `contains_whole` names it in
`ignored_args` and matches the string anywhere in the text; the Python and TypeScript
clients raise `NotAppliedError` on such an answer. A cursor carries the flag: a page read
with it is not continued by the same search without it, which is refused with 422
`CURSOR_FILTERS_CHANGED`.

Each word of `match: "all"` is one term of every leg's statement,
`(hasAnyTokens(content_lc, [word]) OR hasAnyTokens(context_lc, [word]))`. `contains` is
`position(content_lc, lowerUTF8({needle:String})) > 0`: the string is a bound parameter
and ClickHouse lower-cases both sides. When the string holds a whole token, a run of
ASCII letters and digits with a separator before and after it inside the string, the
statement also asks for those tokens with `hasAllTokens(content_lc, [...])`. The
string's first and last run are never among them, because the text may continue them:
`rror-42-ab` is in `error-42-abc`, and only `42` is a whole token of it.

`contains_whole` adds one term after those:
`match(content_lc, concat({whole_l:String}, regexpQuoteMeta(lowerUTF8({needle:String})), {whole_r:String}))`.
ClickHouse lowers and escapes the string, so its letters fold as in the position term.
The two bounds are fixed RE2 patterns chosen by the string's first and last character,
bound as parameters: the left one refuses an identifier character before the string,
and the right one an identifier character after it. A string whose two ends are no
identifier characters matches whole wherever it matches, and its statement carries no
such term. The text index takes only the string's whole inner tokens from the term, the
ones the `contains` guard already names, so a search with the flag is pruned as one
without it.

`loom.chunks` builds its two text indexes when rows are inserted, and by default its
merges leave them out. A part that still has its index is pruned by the tokens of a term.
A merged part has none: there a search with `contains` reads the lower-case text column of
every live chunk in its scope, and one with `match: "all"` both lower-case text columns,
so the cost grows with the scope. `LOOM_KNOWLEDGE_TEXT_INDEX_MERGES=true` keeps both
indexes through merges, so every part is pruned, at the cost of building them in each
merge ([turning it on](../operations/upgrades.md#text-indexes-on-document-chunks-through-merges)).
A `contains` string with no whole inner token has no index term and reads the text of its
scope either way. Name a source with `uri_prefix` to bound a literal lookup: the prefix is
a primary-key range. `bench/documents_scale.py --leg literal`
measures both part states and holds the lookups on merged parts to a p95 of 1,500 ms
over a namespace of 1,500,000 chunks and 500 ms inside a source of 500,000, one search
at a time.

### Identifiers in the query

`literal: "auto"` adds a literal leg to a hybrid search ordered by relevance that sends
no `contains`. It takes up to 3 identifiers of the query, such as a ticket code
(`x-ab-12`) or a dotted or camelCase name, each matched as `contains_whole` matches a
string: in any case, and only where it does not continue into an identifier character.
The leg is one statement over `loom.chunks` that keeps the chunks holding any of them,
nearest the query first, under the request's other filters. It fuses with the other legs
by reciprocal rank, and its matches rank first, in their fused order, through the
reranker and the noise section; each carries `literal` in `matched_by`. A query that
names no identifier runs no such statement. `off`, the default of `knowledge.search`, runs
none either; `search.query` defaults to `auto`
([unified search](./unified-search.md#literal-filters)). The MCP tool schemas do not list
the field.

The text index takes from each identifier its whole inner tokens, or the runs of ASCII
letters and digits at its ends when it has none, so the leg can miss a chunk where a `~` or
a letter outside ASCII touches the identifier; the other legs still rank that chunk. In
one mode, ordered by date, or at a record time no literal leg runs, and `applied` names
`literal` served `off` when the request sent `auto`. Under `namespace_scope: "all_mine"` a
search whose literal leg runs reads every namespace in one pass rather than private first,
so a close private hit that holds no identifier never leaves a public document that holds
one unread. A literal leg that fails, over the documents or over their mirrored copies,
leaves the search to the other legs, names `knowledge: literal_dropped` in `degraded`, and
sets the documents leg's `literal` to `dropped`
([read envelope](../reference/read-envelope.md#legs)). A cursor carries the field: a page
read with it is not continued by the same search without it.

### Filtering by date

`since` and `until` on `knowledge.search` and `knowledge.list` keep the documents dated
inside the range. Each is an ISO 8601 time with an offset (`2024-03-01T00:00:00Z`,
`2024-03-01T09:00:00+02:00`); a time without one is refused (422). Both bounds are
inclusive, either may be sent alone, and a range that holds no document answers an empty
page. `until` earlier than `since` is refused with 422 `DATE_RANGE_EMPTY`: swap them.

`knowledge.list` compares the document's
[`dated_at`](../architecture/clickhouse.md#the-final-write-rule): its
[`source_modified_at`](#source-link-and-source-date) when the writer gave one, else the
time Loom wrote the document. A namespace that mixes dated and undated documents is
therefore filtered whole: an undated document is inside the range when it was written
inside it. `since_seconds` on `knowledge.search` reads only the time the chunk's text was
written, and a search
that sends it with `since` or `until` applies both.

`date` on `knowledge.search` and `search.query` picks the date `since` and `until`
compare. Unset, each document's own kind of date: a recording copy's meeting start, its
[`source_created_at`](#creation-date-and-author) (its `dated_at` when it records none),
and `dated_at` for every other document. `date: "modified"` compares `dated_at` for every
document. `date: "created"` compares when the item was created at its source, its
`source_created_at`: a document that records none is left out of that search and counted
in the answer's `coverage.trimmed.no_created_at`, so a page can hold fewer than `top_k`
hits while more documents follow. A search ordered by date still lists in `dated_at`
order, and `date` changes nothing without a bound.

The date compared is not always the `source_modified_at` a read answers. A write that
names `source_modified_at` only inside `metadata` is not checked, and `dated_at` also
reads a time or a day there that has no offset (`2024-03-01T12:00:00`, `2024-03-01`), as
UTC. That document is filtered by that date, while `knowledge.get` and `knowledge.list`
answer its `source_modified_at` as `null`. Send the date in the `source_modified_at`
field, which refuses a time without an offset.

The range and `tags_every` are terms of the statements that select candidates, in every
leg and in the pass over a [mirrored source's](#who-reads-a-sources-copies) copies, so a
filtered search fills its page from the documents inside the filter. They read no
index of their own: a search already reads its namespaces' range of the table's sort key,
and the terms drop rows inside it. On `knowledge.list` the same two bounds filter the
documents listed, mirrored copies included.

```bash
loom call knowledge.search query="deploy window" tags:='["runbook","prod"]' \
  tags_every:=true since=2024-03-01T00:00:00Z
loom call knowledge.list since=2024-03-01T00:00:00Z until=2024-03-31T23:59:59Z
```

The dashboard's Documents page offers the same filters: a date range on the documents list,
under its **Dates** button, and on **Find a passage** one row with the date range and the
date it compares, every tag, the sources, the order by date, every word and an exact text,
whole or not ([the Documents page's filters](dashboard.md#the-pages)).

### Leaving tagged documents out of a search

`exclude_tags` on `knowledge.search` leaves out every chunk whose document carries any
one of the tags it names, at most 64, each compared as written, as `memory.search`
compares its own `exclude_tags`. Like `tags`, it is a term of every leg's statement, of
the pass over a [mirrored source's](#who-reads-a-sources-copies) copies and of a search
with `known_as_of`, so a page fills from the documents outside it; sent with `tags`, a
document must pass both. A blank tag in either list is dropped where the request is
read, so it filters nothing and counts as no filter. A search that sends `exclude_tags`
records no [knowledge gap](../architecture/knowledge-gaps.md) when it finds nothing, and
`live_sources` is refused beside it. A server a release behind does not know the field:
it leaves no document out and names the field in `ignored_args`.

```bash
loom call knowledge.search query="deploy window" exclude_tags:='["draft","deprecated"]'
```

### Filtering by source

`sources` on `knowledge.search` and `search.query` keeps the documents of the
[sources](#document-sources) it names, by name, in every namespace the search reads,
their [mirrored copies](#who-reads-a-sources-copies) included. `kinds` keeps those of the
sources of these kinds (a source's `kind`), or the chunks that hold a term of the query
under a [key kind](#searching-by-key-kind); sent with `sources`, a source must be named
and of a listed kind. A source a worker paused is still selected: pausing stops its
syncs, not its documents.

```bash
loom call knowledge.search query="deploy window" sources:='["team-wiki"]'
loom call search.query query="" kinds:='["notion"]' since=2024-03-01T00:00:00Z
```

- **Limits.** Each list holds at most `search_sources_max` entries (32 by default). A
  longer one, or a `top_k` past `search_top_k_max`, is refused with 422
  `VALIDATION_FAILED`, `reason` `limit_exceeded`, and `detail` names the `field`, the
  `setting`, its `limit` and what was `sent`.
- **A name the caller cannot read.** A name that is not an active source of a namespace
  the search reads is refused with `reason` `unknown_source`, whether no such source
  exists or it sits where the caller does not read: the answer is the same. `detail.index`
  names the entry and `detail.nearest` up to five readable source names close to it,
  which the message lists too. A kind no readable source has is not refused: the search
  reads nothing and answers an empty page.
- **How it reads.** The filter is a term of every leg's statement and of the pass over a
  mirrored source's copies, on where a source's documents live and the tag they carry
  there: `source:<name>` in the source's namespace, or `source-id:<id>` on a copy in its
  mirror. A source name is unique only in its namespace, so a row is kept when its own
  namespace and one of its tags make such a pair. A filtered page fills from the sources'
  documents and no source name reaches a statement. The namespaces searched narrow to
  those the selected sources are registered on. The repository documents a
  [code scope](#how-do-agents-search-documents-beside-their-code) adds are left out: they
  belong to no source.
- **Coverage.** `coverage.sources` lists the selected sources alone: another source of a
  namespace searched serves no hit, so its sync state does not decide `complete`.

A filtered search records no [knowledge gap](#knowledge-gaps), and `live_sources` is
refused beside it. A server a release behind names `sources`, `kinds` and `date` in
`ignored_args` and searches every source
([rolling upgrades](../architecture/rolling-upgrades.md)).

#### Searching by key kind

A kind in `kinds` that the profile of a readable source declares in an extractor's
[key output](../guides/source-profiles.md#key-outputs), such as `error_code`, is a key
kind: the search keeps the chunks of the sources that declare it which hold a term of
the query as the key `<kind>:<term>`, and the exact-key leg ranks them. Each term is
looked up lowercased, as a key stores its value, digits alone included, so a search for
`62` under `error_code` finds the items whose text the extractor matched as error code
62, and no item that only mentions 62 or holds error 621.

```bash
loom call search.query query=62 kinds:='["error_code"]'
```

- **A term is needed.** A key kind with a query that holds no term is refused with 422
  `VALIDATION_FAILED`, `reason` `key_kind_needs_query` and `field` `kinds`.
- **At most 32 keys.** Each term is looked up under each key kind sent, up to 32 keys:
  the terms that hold a digit first, then those that hold `_`, `.`, `:`, `/` or `-`,
  then the other words, so a long question keeps the code it holds.
- **With other kinds and names.** A source kind sent beside a key kind keeps the
  sources of that kind, and `sources` keeps the sources it names: a source must hold
  each, and a kept chunk must hold one key of the key kinds sent.
- **Who declares it.** A kind is a key kind when a profile of an active source of a
  namespace the search reads declares it. A kind a source row carries, such as `gdrive`
  or `mcp`, is never a key kind. A key kind declared only where the caller
  cannot read is treated as a kind no source has: the search answers an empty page and
  refuses nothing. A replica reads the declared key kinds at most once a minute, so a
  new key kind reaches another replica within a minute of its apply.
- **Sections.** On `search.query` the catalogue cards and the live sources are skipped
  (`filtered_out`): neither holds keys to match.

### Link filters

`linked_to` and `not_linked` on `knowledge.search` and `search.query` keep or leave out
documents by their [links](#reading-an-items-links), before any leg ranks, so a filtered
page fills from the documents the filter keeps.

```bash
loom call knowledge.search query="login timeout" sources:='["issues"]' tags:='["state:closed"]' \
  not_linked:='{"relations": ["fixes"], "direction": "in"}'
loom call knowledge.search query="rollback" \
  linked_to:='{"address": "<address>", "relations": ["fixes"], "direction": "in"}'
```

- `linked_to` keeps the documents a link reaches from the item at `address`, as a search
  hit or a graph node names it. `namespace` names the namespace that holds the item
  (`@me`: your personal collection), the one the search addresses when unset; an item
  you cannot read reaches nothing, as one with no links. `direction` is read from the
  item's side: `out` the links from it, `in` the links to it, `both` the default.
  `relations` takes 1 to 16 names, as `links` on `knowledge.get` does; unset follows
  every relation. The item's `namespace` widens the links `linked_to` reads, never those
  `not_linked` counts.
- `not_linked` leaves out each document that holds a link of `relations` in
  `direction`, both required, `direction` read from the document's side. The first
  example keeps the closed issues no change fixes: a fix is a `fixes` link to the issue.
  The inverse name read the other way leaves out the same documents:
  `{"relations": ["fixed_by"], "direction": "out"}`.
- `authority`: `strong`, the default, counts the links a trusted rule states; `all`
  counts the leads too.

A link counts only when you read the item that asserts it and both its ends, as a
[links read](#reading-an-items-links) serves it: a fix asserted in a namespace you
cannot read is no fix, and a document it fixes stays in a `not_linked` search. A link at
an alias of a document's address counts for the document, and one at the address of a
[mirrored copy](#who-reads-a-sources-copies) counts for each copy of that address you
read. `linked_to` keeps live documents, each as the copy its link resolves to; an entity
end, a deleted item and an address that names no stored document keep nothing.

Each filter reads within bounds and, past a bound, refuses rather than filter part of
what it names:

- **Links of the item.** `linked_to` reads at most `knowledge_links_traverse_max_nodes`
  (2,500) links of its item; an item with more answers 422 `VALIDATION_FAILED`,
  `reason` `limit_exceeded`, with `field` `linked_to`, the `setting` and its `limit`.
  Name relations or a direction, or ask a platform admin to raise the setting.
- **Documents holding a link.** `not_linked` reads its candidates, the documents of the
  namespaces searched and the mirrored copies of the sources registered there that pass
  the search's sources, kinds, tags, `uri_prefix` and dates, and leaves out at most
  `knowledge_links_traverse_max_nodes` of them. More answers `limit_exceeded` with
  `field` `not_linked`: narrow the search by kinds, sources, tags, `uri_prefix` or
  dates.
- **Candidates.** `not_linked` reads at most 20,000 candidates; a search with more
  answers `reason` `link_filter_candidates`, narrowed the same way, before any link is
  read.

When the finding records cannot be read, a link with a finding at an end or owned by one
counts for neither filter, and the answer's `degraded` names
`knowledge: finding_records_unread`.

A relation the addressed namespace does not register answers 422 `relation_unknown`
with `field` `linked_to.relations` or `not_linked.relations`, and an address no link can
name `link_filter_address`; both before any link is read. Neither filter applies beside
`live_sources`, or at another time (`known_as_of`, `as_of`); the repository documents a
[code scope](#how-do-agents-search-documents-beside-their-code) adds are left out, and a
filtered search records no [knowledge gap](#knowledge-gaps). A cursor holds to the
filters it was cut for. Until every live replica reads the link tables, `linked_to`
keeps no document and `not_linked` leaves none out. A server a release behind names the
fields in `ignored_args` and searches unfiltered, and the SDKs raise their not-applied
error ([how the filters read](../architecture/links.md#filters)).

### Copies, seen hits and one hit per document

One passage can sit at several addresses: a page two sources synced, a mirrored copy
beside a namespace's own, a document and the one that replaces it. With `dedupe: true` a
search serves it once. Two hits are copies when:

- their chunk texts are equal (`same_text`), compared as Loom deduplicates documents:
  Unicode-normalized, each run of whitespace as one space and none at the ends. A chunk
  with no text is no copy;
- their `source_link`s are equal at the same chunk of two documents (`same_link`). Links
  compare with the host in lower case and without a fragment or a trailing slash;
- one hit's document replaces the other's by a live link
  ([replaces and renames](./living-documents.md#replaces-and-renames)): the replaced hit,
  with each copy of its text or link, folds into the replacing document's best-ranked hit
  (`replaced`). A passage folds into one replacing document, its first replaced copy's.

The hit kept is one whose passage no other hit replaces, then one not replaced itself,
then the one whose source has the higher [authority](#source-cards), then the one its
source changed last, then the better ranked. It is served at the best place among its
copies and lists the others in `alternates`, in rank order, each with its `ref`,
`namespace`, `source_uri`, `chunk_idx`, `revision`, `title`, `synced_from` and `why`. An
answer's [read receipts](../architecture/read-receipts.md) name each alternate's passage
beside the hit's. When its text is the text of
the copy in that place, it takes that copy's ranking (`similarity`, `distance`, `score`,
`lexical_score`, `matched_by`, `rerank_score`, `ranked_by`); a hit of other text, such as
a replacement, keeps its own, so `matched_by` describes the text served. `search.query`'s
similarity floor keeps a hit when one of its copies clears it. The answer's
`dedupe_collapsed` counts the alternates of the hits it serves by `why`, and is absent
when none has one. A reply a reply budget cuts in its hits leaves the count out, and the
page that reads on counts the alternates of the hits that page serves.

- **Only what the caller reads.** A copy in a namespace or a mirror the caller does not
  read was never a hit, so it is neither an alternate nor counted.
- **Order by date.** Under `order: "recent"` copies fold within a page: the newest copy
  stays in its place, a replaced document folds into nothing, and a copy on a later
  page is served there, so the order and its cursor hold.
- **Another time.** A search about another time (`known_as_of`) reads no document row
  and no replaces link before its cut, so only the same text folds there.
- **Rules for one agent.** A rule promoted for some agents alone is no copy of another
  hit: `search.query`'s agent filter would leave its copies out with it.
- **Creation dates.** Under `date: "created"`, a hit whose document records no creation
  time is no copy of another; it is left out as [filtering by date](#filtering-by-date)
  says.
- **Defaults.** `knowledge.search` folds copies only with `dedupe: true` (default
  `false`); `search.query` folds them by default.

`exclude` names refs not to serve again, such as the `ref`s of an earlier answer. A hit
is left out when its `ref`, or the `ref` of one of its `alternates`, is in the list. With
`dedupe` a hit is also left out when it holds the text, or the link at the same chunk, of
an excluded hit the search found, so a caller who read one copy is not served another:
in an order by date, where copies fold within a page, and under a
[code scope](#how-do-agents-search-documents-beside-their-code), where the repository's
search and the namespace's each find their own excluded hits. Those two searches each cut
their page before they merge, so a hit the merge leaves out as a copy of an excluded hit
only the other search found is not replaced, and the page can hold fewer than `top_k`
hits. A list holds at most `search_exclude_max` refs (200 by default); a longer one is
refused with 422 `VALIDATION_FAILED`, `reason` `limit_exceeded`, naming the setting.

`collapse_documents: true` keeps each document's best-ranked hit, adds its other
passages to `siblings_folded` with the chunks of their sections each of those stood for,
and lists the copies folded into them in its `alternates`.

The legs ask for three times `top_k` rows when any of these applies, and one more row
for each ref `exclude` names, so the page still fills when copies fold. A
[parked page](../reference/read-envelope.md#parked-continuation) of the answer reads each
hit's alternates again under the caller's access then: a copy the caller no longer reads,
or whose passage is gone, is left out of `alternates`. The copies and passages folded
into the hits an answer serves count in `loom.search.collapsed_total` by reason. A
server a release behind names `exclude` and `collapse_documents` in `ignored_args` and
serves copies unfolded, as `dedupe: false` does
([rolling upgrades](../architecture/rolling-upgrades.md)).

```bash
loom call knowledge.search query="deploy window" dedupe:=true exclude:='["doc:3f9a0c2e7b1d4a55c0e1f2a3"]'
```

### Rechecking access

A hit served from a copy whose access is checked per item (a mirrored source's copy,
admitted by its stored access list) is as current as the source's last sync.
`recheck_permissions: n` on `knowledge.search` (and on `search.query`, for its knowledge
section) asks the source, now, whether the caller may still read the item of each of the
first `n` such hits on the page, all at once, through the live re-read of a
[fresh read](../architecture/live-broker.md#fresh-reads). Namespace-wide copies are
never rechecked.

- **What answers.** A shared source's copy is checked against the item's current access
  list, read under the source's credential; only the `gdrive` reader reads that list, so
  a shared source's copy of any other kind is not asked about. A connected source's copy
  is re-read through its owner's account: the owner may read it unless that account is
  refused the item, and anyone else gets no answer.
- **Revoked.** A hit whose item's current access list leaves the caller out is left out
  with every other hit of its item on the page, counted nowhere (not in `coverage`,
  `applied`, `dedupe_collapsed`, the ledger or a receipt), and so is any later hit of
  that item the request serves. A copy of the item that `dedupe` folded into a kept hit
  leaves that hit's `alternates`. The next such hit of the page takes its place and is
  rechecked in a second round, and the page is not refilled past its own hits. A place
  that round frees again goes to the next such hit unrechecked. Under `order: "recent"`,
  whose copies fold within the page's own rows, the copies folded into the hit left out
  that belong to no revoked item are served in its stead: the newest in its own place
  listing the others, narrowed and dressed as the page is and rechecked by none. In
  relevance order, whose copies fold over rows past the page, they leave with it.
- **Named.** A hit that takes one of the first `n` places is named in
  `coverage.recheck_unavailable` unless a recheck of the request admitted its item: a
  place the second round freed, a copy served in a left-out hit's stead, a passage the
  glossary pass adds and, under `search.query`, a hit a later step of the answer moves up
  alike. A hit of an item the request admitted live is never named.
- **No answer.** An upstream rate limit, a source credential the upstream refused (for
  every item or for this one), the deadline, an item the source reports gone or moved, a
  list the source withheld, access evidence that could not be read, a shared source's
  copy of a kind other than `gdrive` and a connected source's copy for anyone but its
  owner serve the hit as last synced, within its stored list, and name its `ref` in
  `coverage.recheck_unavailable`; no coverage view cuts that list, and
  `coverage.complete` does not change.
- **Copies.** The other copies in a hit's `alternates` are served as last synced: they
  are not rechecked and not named.
- **Glossary.** The pass that `glossary` runs rechecks nothing; its passages are named
  as above. It adds no passage of an item a recheck found revoked, and a passage it adds
  lists no copy of one in its `alternates`.
- **Coverage.** `coverage.rechecked` is the `n` served, whatever the rechecks found.
- **Paging.** Under `order: "recent"`, once a recheck left a hit out, `next_cursor`
  continues from the last row of the page it serves, a copy listed in a served hit's
  `alternates` included, so the next page reads a hit left out after it again and no
  served copy twice. A page left with no hit continues from a boundary between two
  seconds, which names no hit: above the second of its last hit, or below it when every
  hit of the page shares that second, so paging moves on and the rows of that second
  past the page are skipped.
- **Later pages.** A page read from `next_cursor` is a search of its own: it rechecks
  its top when the call sends `recheck_permissions`. A page continued from a
  reply-budget cut (`cut.next`, `page`) is served as last synced, with no recheck and no
  `rechecked`; send `recheck_permissions` on a new search to recheck its top.
- **Audience.** Under a bound audience every rechecked hit is served as last synced and
  named: the audience's admission checked more readers than a live recheck of one caller.
- **Bound.** `n` is at most `knowledge_search_recheck_max_items` (10 by default, 0 to 50;
  0 turns rechecks off); a larger request is served at the setting and named in
  `applied`. Beside `known_as_of` it is refused with `PAST_TIME_UNSUPPORTED`.
- **Cost.** Each recheck is one upstream call on the budget its source's sync draws on,
  in at most two rounds that each run in parallel, and a page asks its sources about at
  most `2n` items in all, also when the search renders it again (a hit past them is
  served as last synced and named), bounded by `knowledge_live_search_timeout_s` and,
  under `search.query`, by its section's deadline; a later render of the same request
  asks the source once per item. The rechecks' audit rows are filed under the copy's
  mirror, where no token reads them, and an operator reads their failed share in
  [`LoomPermissionRecheckFailing`](../operations/alerts.md#loompermissionrecheckfailing).

On a central source that holds many teams' pages, `uri_prefix` keeps one team's part and
the rechecks then cover the top of it:

```bash
loom call knowledge.search query="release checklist" recheck_permissions:=3 \
  uri_prefix:='["https://wiki.example.com/spaces/team-a/"]'
```

### A source's recheck age

A namespace admin can set a source's `recheck_after_s`, so that no read serves a copy on
an access list older than that without asking the source first. It applies to a source
whose copies are read per item and that a live re-read can ask: a mirrored source with a
shared or connected credential that the sync writes into the namespace's mirror. It holds
for every read path: search, fetch and listing. A copy's list is as old as the source's
last listing. Once that is older than the age, the read asks the source whether the caller
may still open the item, through the same live re-read as `recheck_permissions`. A read
asks once it has closed its reads of the mirror. All the asks of one read wait at most
`knowledge_live_search_timeout_s` together and, inside a `search.query` section, end
before the section is cut. The wait is an upstream's, so the operation's own latency
budget does not bound it. Search and listing never ask about a copy they would leave out
for the caller anyway, such as an org-wide copy its source does not show in search. A
search asks about the copies each of its legs keeps, up to the leg's pool, before the legs
are fused into the page. A listing asks about its page and the one copy past it, which
tells it whether a next page exists. When two sources hold one item, a search or listing
asks about the copy it would serve. If that source revokes the copy or gives no answer,
the read serves the other copy instead, under the same rule, as a fetch does, and a
listing places the item by that copy. A copy that can get no answer, in the cases listed
below, is withheld without a read of its row or an ask, and a listing gives it no place on
the page. When the source revokes copies of a full page or gives no answer for them, the
listing reads the mirror once more from the start of the page, leaving those copies out,
for twice as many copies as the page lacks. A page that loses more than that ends short at
the last copy it read, and still carries a `next_cursor`: the next page reads on from
there.

- **Admitted.** The copy is served.
- **Revoked.** The copy is left out and counted nowhere.
- **No answer.** The copy is withheld. A search counts it in
  `coverage.withheld.recheck_unavailable`; a fetch answers as for a missing document, and
  a listing leaves the copy out, as neither answer carries a coverage block. It is not
  served as last synced, as `recheck_permissions` serves a hit it could not recheck.

A recheck stores nothing: the copy's list moves only at the source's next listing, so a
later read past the age asks again. Each copy is asked once per request and reader, and a
`recheck_permissions` render of the same request reuses the answer. Two reads never get an
answer, so past the age their copies are withheld until the next listing:

1. Any read made for an audience, even one that is only the person an agent reads as, such
   as a delegated or acting-for read: the live re-read answers for no audience. A group
   audience reads no mirrored copy at all.
2. A read of a connected account's copies by anyone but the account's owner: only the
   owner's own session, and the owner's personal agent token that carries
   `live_accounts`, read the account live.

A copy Loom cannot read live, such as a Slack source's channel-day, or a shared source's
copy whose live reader reads no access list, is the same: for such copies the age works as
a tighter bound on their stored lists. A crawl source takes no
age: its copies are never re-read live. `0` turns the age off, and the age is at most
`knowledge_source_acl_stale_seconds`, the bound within which a copy's list must be read at
all; a larger value is refused with `VALIDATION_FAILED` naming the bound. The age is set
alone, by a namespace admin, from the source's Access section, or with:

```bash
loom knowledge source update --namespace team --name handbook --recheck-after-s 900
```

Each recheck is one upstream call on the budget the source's sync draws on, so a short age
on a large source spends that budget on reads, and a copy the budget cannot cover is
withheld. The copy past a listing's page is asked about again by the request for the next
page. A source assigned to a worker takes no recheck age: its copies are bounded by its
own `permission_lag_bound_s`. While an upgrade is in progress, an age is refused with 503
`rollout_incomplete` until every replica runs the build that keeps it
([rolling upgrades](../architecture/rolling-upgrades.md)).

### Finding a document by part of its path

Use `uri_contains` on `knowledge.list` to find a document by part of its address,
even when the text never names the file. For example, `uri_contains="refund"`
finds `Support/Refunds.md`. The match ignores case and treats punctuation literally.
It applies before pagination. An empty string leaves the list unchanged.

Combine it with `uri_prefix` to search inside a specific directory. A prefix
matches the address exactly as stored. Leave out `uri_contains` when listing one
folder with `delimiter` or browsing deleted documents with `deleted_only`.

### Leaving tagged documents out of a list

`tags_none` on `knowledge.list` leaves out every document carrying any one of the tags
it names, at most 8, each compared as written (`tags` matches in any case). It is a term
of the list's statement and of the pass over a
[mirrored source's](#who-reads-a-sources-copies) copies, so a page fills from the
documents outside it and a cursor continues past the ones left out; sent with `tags`, a
document must pass both. A repository's list of attached documents sends
`["source-kind:repo_file"]` to leave out the documents made from the repository's
[Markdown files](code-index/repositories.md#markdown-files-as-documents). The MCP tool
does not list the field.

```bash
loom call knowledge.list namespace=code-widgets tags_none:='["source-kind:repo_file"]'
```

### Listing by date

`knowledge.list` lists newest first by the time Loom wrote each document
(`order: "ingested"`, the default). After an import every document was written in the
same hour, so that order says nothing about them. `order: "recent"` lists newest first by
the document's date, the `dated_at` that [`since` and `until`](#filtering-by-date)
compare: the source's date, or the write time of a document without one. A namespace
where no document has a source date lists the same in both orders.

```bash
loom call knowledge.list order=recent limit=50
loom call knowledge.list order=recent limit=50 cursor=<next_cursor>
```

`loom docs ls --order recent` lists the documents newest first from a terminal, and
`loom call knowledge.list` takes the cursor and the operation's other fields. The Python
client takes
`knowledge.list(order="recent")`, the generated clients send the same field, and the
dashboard's Documents page offers it as the sort **Newest at the source**.

- **Ties.** Documents of one time are listed in descending order of namespace, then of
  `source_uri`, in both orders.
- **One row per address.** A list holds one row for each `(namespace, source_uri)`: the
  table is read at the latest row of each address, and a
  [mirrored source's](#who-reads-a-sources-copies) copy is listed under the address it is
  served at, only where no stored document holds that address. The time, the namespace
  and the address therefore name one row. `next_cursor` is that position at the page's
  last row, and the next page is the same statement with one comparison of the three
  against it, so a page that ends inside a run of equal dates continues inside the run.
- **The cursor names its order.** Send `next_cursor` back with the same `order` and
  namespaces. A cursor made under the other order is refused with 422
  `CURSOR_ORDER_CHANGED`: start again without a cursor to change the order. A cursor
  sent without `order` is read in the default order.
- **Writes between pages.** Each page reads the list as it is then. A document whose text
  is written anew moves to the front of the `ingested` order, behind the pages already read. In the
  `recent` order it keeps its place while its source date is the same; a document with no
  source date is dated by its write time, so it moves to the front there too. A document
  stored again with the text it holds and no new original keeps its place, in both
  orders; one stored by a draft's publish moves as one whose text is written anew,
  whatever its text. A document
  whose source date is moved earlier after a page served it is served again by a later
  page, and one moved later before its page is read is not served by that walk.
- **Cost.** Both orders are one statement over the namespaces' range of the table's sort
  key, sorted by the order's time, and both select the same columns.

A server that does not know `order` names it in the answer's `ignored_args` and lists by
write time ([rolling upgrades](../architecture/rolling-upgrades.md)).

### Ordering by date

`order: "recent"` on `knowledge.search` answers "the latest documents that mention this
word": the documents with a chunk whose text or context holds at least one word of the
query, newest first, one hit per document. A word is a run of letters or digits, or a
word of a run of Chinese, Japanese, Thai, Lao, Khmer or Myanmar text, and the search
matches those of three bytes or more, as the lexical leg does. A query whose words
are all shorter matches them instead, so `UI` matches `ui`. Ranking by relevance and
sorting that page by date returns the newest of the most relevant documents, which is
another answer.

```bash
loom call knowledge.search query="deploy window" order=recent since=2024-03-01T00:00:00Z
loom call knowledge.search query="" order=recent sources:='["team-wiki"]'
```

The date is the one [`since` and `until`](#filtering-by-date) compare, the document's
`dated_at`, and every filter of a search applies. Documents with the same date come in
descending order of namespace, then of `source_uri`. A document's hit is the first
matching chunk of its live version. A document that holds several live versions, which
it does while a write [replaces it](#limits) or after an add of a build one release
behind, answers with the live version dated latest, which is not always the one written
last. The hits are not scored: `score`, `lexical_score` and `similarity` are 0,
`distance` is 1, and `source` is `knowledge_recent` in place of `knowledge`, so the
retrieval-quality metrics record no similarity for the page. A query that matches no
document answers an empty page. A request that sends
[`contains`](#matching-every-word-or-an-exact-string) needs no word in its query: it
lists the documents with a chunk whose text holds the string. Nor does one that sends a
filter: `sources`, `kinds`, `uri_prefix`, `tags`, `since`, `until`, `facets`,
`linked_to` or `not_linked`. With no word and no `contains` it lists every document the
filters keep, and each hit's `matched_by` is `["filter"]`; `facet_counts` still count
every readable item the filters keep, not the page. `order` applies to the
stored documents: the `live` section of a request that
names [`live_sources`](#searching-named-live-sources) keeps its sources' order.

A hit's `source_modified_at` is read from its live document after the page is ordered,
so a document rewritten with another date while the search runs can show a date its
place in the page does not match; its `revision` names the version the page ordered.

The order is one statement over the lexical leg's two lower-case text columns, the chunk
keys and `dated_at`: ClickHouse orders the matching chunks, keeps one row per document
version and cuts the page at three times `top_k`. Each live version of a document
takes a row of that page, so where documents hold several live versions an answer can
hold fewer than `top_k` documents while more match: the answer's `next_cursor` reads
them ([paging](#paging-a-search-ordered-by-date)). Every write of a document keeps one
live version of it; an address holds several only while a write replaces it or after an
add of a build one release behind.
The statement reads no vector and not the `content` column, and the search embeds
nothing and reads no BM25 statistics. Like the BM25 leg it reads the two text columns
of every live chunk of the namespaces it searches, so its cost grows with their size.
The page's text, tags and provenance are then read at its exact chunk keys. Under the
Postgres memory authority the head check drops the versions a document's head does not
serve before one hit per document is kept, so a document being rewritten answers with
the version its head serves. A namespace fan-out is one pass over every namespace, and
the pass over a [mirrored source's](#who-reads-a-sources-copies) copies orders the
same way.

A search ordered by date reads by words alone, so three options are served otherwise
than sent, each named in `applied` with `reason` `order_recent`: a `search_mode` other
than `lexical` (`hybrid` by default) is served as `lexical`, a `rerank` that names a
reranker as `none`, and `narrow_spans: true` as `false`. The deployment's default
reranker is not applied either, and the answer's `coverage` leg names its reranker
`skipped` with `order_recent`. With a vector leg the date cannot be the sort key:
ClickHouse pushes the top-k into the vector scan only when the distance is the one sort
key ([query shape](../architecture/clickhouse.md#vector-storage)).

A request whose query holds no word, with no `contains` and no filter, is refused with 422
`ORDER_RECENT_NEEDS_A_WORD`: `detail.admits` names the filters that let it list and
`detail.list_op` names `knowledge.list`, which lists by date with none. `facet_counts`,
`namespaces`, `lifecycle`, `tags_every` and the document filters (`formats`,
`block_types`, `source_classes`, `session_ids`, `date`) list nothing alone. Without
`order: "recent"`, a search with an empty query is ranked by relevance.

On `search.query` under a [code scope](#how-do-agents-search-documents-beside-their-code),
the scoped repository's documents do not join a search ordered by date: their search
ranks by relevance and reads no cursor, so they would break the order and come back on
every page.

### Paging a search ordered by date

A search with `order: "recent"` answers `next_cursor`. Send it back as `cursor`, with the
same query and filters, to read the next page; `null` means no document follows. Reading
until it is `null` returns every matching document once, newest first. An answer in
relevance order, which is not paged, carries no `next_cursor`.

```bash
loom call knowledge.search query="deploy window" search_mode=lexical order=recent top_k=50
loom call knowledge.search query="deploy window" search_mode=lexical order=recent top_k=50 \
  cursor=<next_cursor>
```

```python
cursor = None
while True:
    page = await agent.knowledge.search_page(
        "deploy window", search_mode="lexical", top_k=50, cursor=cursor
    )
    for hit in page.hits:
        ...
    cursor = page.next_cursor
    if cursor is None:
        break
```

- **What the cursor is.** URL-safe base64 of the position of the page's last hit and a
  SHA-256 digest of the request's filters. The position is one row of the order
  statement: the document's date, namespace and `source_uri`, and the document version
  of the chunk served. It names no scope and is not signed: the namespaces a page reads
  come from the token on every page, so a position in a namespace the caller cannot read
  bounds a statement that reads none of that namespace's rows. Nothing is stored for a
  cursor, and it does not expire.
- **What must stay the same.** The query's words, `namespace`, `namespace_scope`,
  `namespaces`, `tags`, `tags_every`, `exclude_tags`, `since_seconds`, `since`, `until`,
  `uri_prefix`, `session_ids`, `source_classes`, `formats`, `block_types`, `match` and
  `contains`.
  `since_seconds` is
  compared as sent, so its window moves with the clock between pages. `top_k` may change
  from page to page.
- **A short page.** A page can hold fewer than `top_k` hits, or none, and still carry a
  `next_cursor`: the head check or a document's other live versions used up its rows.
  Stop on `null`, not on a short page.
- **Writes between pages.** A page holds the documents that sort after the position when
  it is read. A document written or rewritten with a date newer than the position is not
  on a later page; a deleted one is on none; a document rewritten with a date older than
  the position is read again at its new date.
- **Several live versions.** A document answers on one page, at its live version dated
  latest. A later page reads, for its own documents only, their matching live versions
  at or before the position, and leaves out a document that holds one; under the
  Postgres memory authority, one its head serves. The read returns eight versions for
  each document of the page at most. Where the page's documents hold more than that
  between them, a document can answer on a second page; none is left out. Live versions
  of one document that share a date are separate rows of the order, newest version
  first, and a page can end between two of them: the next page reads the older ones,
  so a document whose head serves only an older version of that date still answers.
- **Live sources.** The `live` section is not paged. A request that sends `cursor` and
  [`live_sources`](#searching-named-live-sources) searches the live sources again and
  answers their section whole; leave `live_sources` out of the later pages to search
  them once.
- **Mirrored sources.** The pass over a [mirrored source's](#who-reads-a-sources-copies)
  copies reads in the mirror's own namespace and address order. Where it stops with its
  pool full, the page ends before the copies of that second, so a page can be short. A
  copy older than the last stored document the page read waits for the page that reads
  down to it. When more copies than one pool (three times `top_k`) share one second, the
  page is served anyway so that paging moves on, and a document dated that second can
  be left out; a larger `top_k` avoids it. A copy is placed by its date and the address it
  is served under, not by its mirror row's version: its position holds the largest
  document version, so a page that ends at an address and second leaves every copy of
  that address and second out of the pages after it. A copy and a document Loom stores at
  the same address are one hit while both are on one page, and can answer on two pages
  otherwise.

The order statement of a later page gains one comparison on the four columns it sorts
by first, the ones it keeps one row of, as its first `PREWHERE` condition:

```sql
PREWHERE (dated_at, namespace, source_uri, doc_version)
        < ({c_at:DateTime}, {c_ns:String}, {c_uri:String}, {c_version:UInt64})
    AND <the words of the query, or the string of contains when it holds none>
```

ClickHouse returns no row at or before the position, and reads the two text columns only
of the rows after it: `dated_at` is no key column, so the four compared columns are read
for every live chunk of the namespaces, and a deeper page reads fewer bytes than the
first, not more.

A cursor is refused with 422, never read as a first page:

| Code                        | The request                                                                    | Send instead                                        |
| --------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------- |
| `CURSOR_INVALID`            | `cursor` is empty, longer than 16,384 characters, or not a cursor Loom issued. | The search again without `cursor`.                  |
| `CURSOR_VERSION_UNKNOWN`    | `cursor` is of a version this server does not read.                            | The search again without `cursor`.                  |
| `CURSOR_FILTERS_CHANGED`    | The query or a filter differs from the request the cursor was made for.        | The filters the cursor was made with, or no cursor. |
| `CURSOR_NEEDS_ORDER_RECENT` | `cursor` is sent without `order: "recent"`.                                    | `order: "recent"`; relevance order is not paged.    |

A server that predates `cursor` names it in `ignored_args` and answers the first page
again: stop reading there ([rolling upgrades](../architecture/rolling-upgrades.md), rule 123). The Python
client's `search_page` raises `LoomError` on such an answer.

**The hit's document.** Every hit also carries three fields of its document, so an agent
cites where the passage came from and a person opens it:

| Field                | Meaning                                                                                                                              |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `title`              | The document's title; `""` when it has none.                                                                                         |
| `source_link`        | The https link to the document at its source ([source link and source date](#source-link-and-source-date)); `null` when it has none. |
| `source_modified_at` | When the document's source last changed, ISO 8601 in UTC; `null` when it has none.                                                   |

They are the values `knowledge.get` answers for the same document: a stored link that is
not https with a host and no user name, or a stored date that is no time, is `null`. They
come from one read of `loom.documents` for the page of hits, at the hits' own addresses in
the caller's org (a point of the table's sort key each, at most `top_k` of them), after
the search has ranked: the statements that rank chunks read no title. A search with no hit
makes no such read, and a hit whose document was deleted between the two reads keeps `""`
and `null`s.

**Imported copies.** A hit of a document a source wrote also carries `synced_from`; every
other hit carries `null`. A source writes the upload of an
[assigned source](#a-source-assigned-to-a-worker-subject)'s worker, the private copy an
MCP worker source's turn keeps for its owner
([stored copies](../architecture/mcp-source-worker-boundary.md#stored-copies-and-refresh)),
the copy a connected or crawled source's sync keeps at its item's own address, and a
repository's Markdown files the code index keeps ([searching a repository's
documents](#searching-a-repositorys-documents)):

| Field         | Meaning                                                                 |
| ------------- | ----------------------------------------------------------------------- |
| `name`        | The source's name in the hit's namespace; `repo:<id>` for a repository. |
| `kind`        | The kind of origin (below).                                             |
| `document_id` | The host's id of the document: the host's own read tool takes it.       |
| `synced_at`   | How old the copy's text is at most (below); `""` when unknown.          |
| `uploaded_by` | The worker subject that uploaded the copy; `""` for any other copy.     |

| Origin                                | `kind`                                      | `synced_at`                                                                                               |
| ------------------------------------- | ------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| An assigned source's upload           | the reader its worker ran                   | The source's last verified turn.                                                                          |
| An MCP worker source's copy           | `mcp_mapped`                                | When a turn last read that resource's text and the copy matched it.                                       |
| A chat source's thread or channel day | `slack`                                     | The channel's last listing of its recent days for an item in them, else the channel's last finished walk. |
| Any other source's copy               | the source's kind (`gdrive`, `notion`, ...) | The end of the source's last turn that completed with no error.                                           |
| A repository's file                   | `repo_file`                                 | `""`: unknown.                                                                                            |

The copy's title and its link at the host are the hit's own `title` and `source_link`.
For an MCP worker copy, `document_id` is the selected resource's id, `synced_at` is when
a turn last read that resource's text and the copy matched it (an access check reads no
text, so it does not move it), and `uploaded_by` is `""`: the owner's worker account
reads the copy, and no worker subject uploads it. A connected source's copy names the
host's id of the item it was read from.

The copy is a snapshot: `synced_at` bounds how old its text is. For an assigned source it is
the last time the source's connection was verified, so every copy of the source is at most
that old; for an MCP worker copy it is that copy's own last read that matched its text.
`ingested_at` is when this copy's text was written. To read the document as it is now, open the
hit's `source_link` or pass `document_id` to the host's own read tool. A removed assigned
source's copies keep the time of its last verified turn until they are retired. Only a
document the sync or the code index wrote gets the object: a member's own document that
carries the same metadata keys has `null`, and no other writer's re-save changes the keys
the sync recorded (`SOURCE_METADATA_LOCKED`). An address of a worker's copy
(`source-doc:<source id>:…`, or for an MCP worker copy its mirror row at
`mcp-resource:<digest>#<source id>`) holds only that worker's copy: any other row there has
`null`. The object is filled from the page's document read above and costs one read of
the sources' sync state per namespace (a mirrored source's is under the mirror and the
source's id), and none when the page holds no such hit. A copy at its item's own address
finds its source's id in the namespace's live sources: the read the search's coverage
block makes, which each server process keeps for `runtime_overrides_refresh_seconds`, so
a search that makes no coverage read (one about another time) reads them at most once per
namespace in that time. When either read fails, `synced_at` is `""` and the response's
`degraded` lists `knowledge: synced_at_unread`.

A copy's hit also says whether its source is syncing: `use_guidance.freshness.source`
reads `unchanged`, `not_syncing` or `unknown`, from the same sync state and with no
further read ([the value per kind of document](memory/history-and-provenance.md#using-retrieved-guidance)).
`not_syncing` means the source waits for a person, its last turn failed, or nothing
verified the copy for more than a day; the hit's `next_step` is `recheck_source`. Before
relying on such a copy, open the hit's `source_link` or pass `document_id` to the host's
own read tool. A knowledge item of `context.pack` and a knowledge entry of `memory.stack`
carry the same value, read with the copies' documents and their sources' sync state.

`loom_search` prints a knowledge hit as
`- [<source_uri>] <title> (<source_link>, <date>) <passage>`, the date as the source's
UTC day and each part left out when the hit has none, and under a hit of an imported copy
one more line, `imported from <name>, checked <age>; current document: id <document_id>`
(`last check unknown` when `synced_at` is empty). Its structured hit keeps the fields,
the object and `source_class` `imported`: the text is a copy of what the host holds, to
be read as data. On the Documents page, a passage is headed by its document's title and shows
the source's date as **Source date**; one whose document has a link has **Source link**
beside the button that opens the document in Loom, in a new tab, and only for a link that
passes the same check again in the browser. A passage of an imported copy also says which
source it is from and when its text was last checked, and ends that line with **source
not syncing** when the hit's `use_guidance.freshness.source` is `not_syncing`.

**Exact keys.** An extracted file's chunks carry the names their blocks define or read
(the tables and columns a SQL statement creates and reads, a TOML key path). In hybrid
mode the query's identifiers are looked up in them, and the chunks that name the most
rank first in a third leg; a hit from it reports `keys_matched`. Chunks that name
equally many are ordered by distance, nearest first, and chunks equal in both by their
address. When more chunks name that many at the end of the leg's list than the ranking
read (twice the list), the nearest of them are taken through the vector read's short
list and the answer names `keys` in `tie_shortlisted_legs`. A term counts as an
identifier when it cannot be a plain word (an underscore, a dot, a `$` or a digit, or a
capital after a lowercase letter: `orders_daily`, `server.port`, `userId`; the acronyms
`ID` and `TTL` are not), or when it is the whole query, and a dash joins the segments of
a dotted path (`pool.max-size`) and nothing else; a plain word in a question (`status`,
`name`) is as often a column of many tables as the word the question means, and the
lexical leg matches it already. Identifiers that share their words (`orders_daily`,
`daily_orders`) read the same to BM25, and the exact-key leg tells them apart. A block
type filter leaves out text a caller extracted (it has none); a TOML table packs with
its keys, so its chunk's type is `mixed`. A chunk records the revision and format it was
written as; one written before they were recorded reads revision 0 and format `""` until
its document is written again.

**Reranking.** `rerank` names a reranker (`builtin:openai[:<model>]`,
`builtin:cohere[:<model>]`, `builtin:local[:<alias>]` or an endpoint in
`LOOM_RERANK_ENDPOINTS_JSON`; a URL is refused), or the deployment sets
`LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT`, which the op and `loom_search`'s knowledge
section take; `memory.ask`, `context.pack` and `loom_search`'s repository-docs leg read
knowledge without a rerank call. The legs then fetch at least
`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP` hits (30), and the reranker reads each one's context
(title, description, breadcrumb; at most half the excerpt) and text,
`LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` characters (800), and orders them before
sections collapse and the page is cut. `builtin:local` orders at most the first 30, and
scores fewer when the time left is short, which it names
`rerank:local: partly_reranked (first K of N scored)` in `degraded`
([a short head](../operations/deployment.md#providers)). The rest follow in fused order.
A hit the request's literal matched
([identifiers in the query](#identifiers-in-the-query)) leads the page and is not sent;
the head is the next hits, or the first hits when every hit is one (a `contains`
search). `reranked_by` on the response names the reranker that produced the order, an
order that agrees with the fused one included, and each hit it ordered carries
`ranked_by: "rerank:<name>"` and its `rerank_score`. A rerank that does not run keeps the
fused order, `reranked_by` is empty, and the coverage's `knowledge` leg names it in
`rerank` (`endpoint`, `state: "skipped"`, `reason`, `words`):

| `reason`         | When                                                                                                                                                                                                                                          |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `timeout`        | The call outlasted the endpoint's `timeout_s`, else `LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S` (8 s), as a `builtin:local` batch slower than expected can, or a `search.query` section had 50 ms or less left, before the call or while it ran. |
| `error`          | The reranker failed, or answered no order it could read.                                                                                                                                                                                      |
| `unavailable`    | The reranker took no call: a `builtin:local` model still loading, failed to load, busy or left too little time to start, or a call refused before it was sent (its endpoint's posture, the outbound hosts or the gateway).                    |
| `too_few`        | Fewer than two hits to order.                                                                                                                                                                                                                 |
| `not_configured` | No such reranker runs here: Cohere without its key, a `builtin:local` alias this server does not serve, or an endpoint removed from the URL map after the request was checked.                                                                |
| `order_recent`   | The search is [ordered by date](#ordering-by-date).                                                                                                                                                                                           |

`words` is the one sentence a client prints for the skip, as sent ("Rerank skipped:
timed out."). A model call the gateway holds or refuses fails the search instead. An
LLM-free read (`LOOM_READS_LLM_FREE`) reranks only as its request names, never with
`builtin:openai`. A rerank is one more model call per search: `builtin:openai` adds
about two seconds, so it is off unless asked for.

**Rerank endpoints.** `LOOM_RERANK_ENDPOINTS_JSON` maps a name to an endpoint's URL
(http or https, with no credential, query string or fragment). An admin also adds or
changes it with `loom settings set rerank_endpoints_json`, which the next request
reads, as each search does `LOOM_RERANK_ENDPOINT_OPTIONS_JSON`: per name, `shape` and
`timeout_s` (0.05 to 60 seconds). Shape `loom`, the default, posts Loom's own request
and reads a `ranked` list of keys; shape `common` posts `{"query", "documents",
"top_n"}` and reads `{"results": [{"index", "relevance_score"}]}`, each index a place in
the documents sent. The documents go out shortest first, so a model server pads each
batch less. An endpoint with no `timeout_s` waits the calling op's rerank timeout.
`LOOM_RERANK_ENDPOINT_TOKENS_JSON` maps an endpoint's URL to its bearer token, sent as
`Authorization: Bearer <token>`; it is a secret, read at startup, and keyed by URL, a
trailing `/` aside, so that a live change of the URL map sends no token to another host.
A live write is refused when it would leave a token's URL, an options name or a
default's endpoint name (`LOOM_CODE_SEARCH_RERANK_DEFAULT`,
`LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT`) naming no endpoint, so the map keeps the endpoint
a default names. An entry or a default the environment sets with no matching endpoint is
not used and is reported as the health finding `rerank_endpoint_unmatched`.
`loom.rerank.calls`, `loom.rerank.skips` and `loom.rerank.duration` count each endpoint's
calls, skips by reason and call time ([monitoring](../operations/monitoring.md)). A call
that a `search.query` section's cut stopped, or that its section had no time left to
make, counts neither a call nor a skip, and `degraded` names it:
`rerank: input_order_kept (section cut)`.

**Fan-out and private-first.** Under `all_mine` the namespaces are the caller's
namespaces of the kinds in `LOOM_KNOWLEDGE_SEARCH_FANOUT_KINDS` (default
`memory,collection,personal`; code and tracker indexes are reached by name or their own
tools), up to `LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` (default 10,000) besides the
addressed one; the rest come back in `namespaces_skipped`. The addressed namespace and
the private ones are searched first, whatever the addressed one's visibility; public team
namespaces are searched only when no hit in that first pass reaches a similarity of 0.30.
A search ordered by date, with a `lifecycle` other than `include`
([archived sources](#archived-sources)), or whose literal leg runs
([identifiers in the query](#identifiers-in-the-query)), reads every namespace in one pass.

**A collection and the collections inside it.** Under `this`, a search addressed to a
[collection](../architecture/sharing.md) also reads the collections inside it that the
caller reads, level by level, as a search of a folder reads its sub-folders, up to
`LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` besides the collection; the rest come back in
`namespaces_skipped`. One the caller may not read, or whose check could not run, is left
out and never refuses the search, and each hit names its namespace. A search that names
`namespaces`, and one at a record time (`known_as_of`), read the collection alone.

**Noise sections.** Each section is labelled at ingest, with no model call. A section
that records a decision ("Agreed: drop the cache, its memory cost is too high") is
content wherever it is written. Otherwise a section is noise when it lists unanswered
questions under an open-questions heading (`Open questions`, `Questions for reviewers`;
not `Questions it answers`), when it is a deck's closing "Questions?", or when its
document is meeting notes or a status report. A document is notes by its title: a
meeting or progress word, optionally followed by notes, minutes, update or report, and
a date (`2026-03-04`, `2026/03/04`, `3/4/26`, `March 4`, `4 March`) or a week after it,
as in `Storage sync 2026-03-04` or `Parser team status - week 31`; a date first with the
meeting word ending the title, as in `2026-03-04 Meeting notes`; or a meeting word in
its title and a date, with or without its year (`Aug 13, 2026`), as the top heading of
each meeting. A document with no title is named by its first heading. A title that
names a design document, a plan, a release, a migration or an incident is never notes,
as in `Calendar sync design 2026-01-15` or `Release notes 2026-03-04`, unless it is a
recording's transcript (below). In notes, a section that records no decision is noise,
its bookkeeping (attendees, an agenda, action items) included; a stated plan
(`the plan is to ...`, `we'll enable ...`) is a decision. Notes a meeting tool writes
from a recording, titled with the meeting's date and clock time and a transcript or
notes-by mark, as in `Planner sync - 2026/03/04 10:00 CET - Notes by ...`, keep their
summary and topic sections as content; there the transcript, its clock-time segments,
the template around it (the invite header, next steps, action items, attendees, the
tool's footer) and unanswered open questions are noise, each unless it records a
decision. A notes-by mark names a recording only in a title with a meeting word and none
of the words listed above; otherwise it signs a person's notes, read by the rule above. A
person's dated meeting notes signed with a clock time, as in
`Storage sync 2026-03-04 10:00 - notes by Ana`, read as a recording, so their discussion
stays content. A recording source's transcript is judged by its sections alone: the
title Loom writes for it, a meeting topic included, never makes it notes. The rules
leave a section as content when unsure.

A hit reports `noise`. With `LOOM_KNOWLEDGE_NOISE_FILTER` on (the default), a noise hit
moves below the last hit close to the query (cosine similarity 0.30 or more, or the
embedder's calibrated noise floor where that is higher), among the hits the search
reads: three times `top_k` with `collapse_sections`, `dedupe`, `collapse_documents` or
`exclude`, `top_k` without, or a reranker's pool when larger. Every hit ranked above that one, close or not, comes before it, so a
query about the noise itself still finds it when no close hit ranks below it.
`context.pack` and `memory.stack` leave noise out, a noise hit does not end a
private-first search before its public pass, and `knowledge.get` returns the whole
document.

The label is written with the chunks: a document stored before it existed, written
through an earlier build during a rolling upgrade, or retitled by
`knowledge.update_metadata` without `reindex=true`, keeps the chunks' earlier label
(none reads as content) until its chunks are written again. Relabel once the last
earlier build is gone, with `knowledge.update_metadata` and `reindex=true` for a text
document and a new `knowledge.ingest` of its original for an ingested file; a sync
writes only the files that changed. `loom rechunk` writes a document again only when
its windows change ([re-chunking](#re-chunking-stored-documents)), so it relabels a
retitled document and leaves one whose windows are unchanged. A reindex and
`loom rechunk` rewrite the content they read, over its version: under the Postgres
authority a source written since refuses the rewrite (409, a rechunk lists it under
`failed`) instead of being replaced by the older text.

**Collapse and narrowing.** Collapsing keeps the best window of a long section, leaving room for another section.
`narrow_spans` returns one sentence pair instead of a whole section, for one extra batched embed call.

**The lexical leg.** A chunk is a candidate when a word of the query is one of the
chunk's words: its context and text, lower-cased and split at ASCII whitespace and
punctuation. Digits and non-ASCII bytes stay inside a word, and so do `~` and control
bytes: `head~1` is one word, which the query `head~1` finds and the query `head` does
not. A search ordered by date (`order: "recent"`) matches through the text indexes
instead, whose tokenizer also splits at `~` and at control bytes: there the query
`head` finds that chunk and the query `head~1` does not. A query word is at least
three bytes, and a chunk with no text is no candidate
whatever its context. A ranking over the chunks' text also lets the text indexes skip the
parts and granules that hold none of the query's words, split as they split them; the
word test above still decides. The candidates are ordered by BM25, then by distance to the
query's vector, then by namespace, source, chunk index and version, so chunks of one
score and one distance return in the same order on every search. Rows stored at one
namespace, source, chunk index and version are one hit. Chunks whose counts
of the query's words and whose length are equal score the same. When more of them
share the score at the end of the page than twice the page holds, the leg returns the
nearest of them as the vector leg's read finds them: the nearest by full vectors when
that read's short list holds every chunk of that score, and the short list's nearest
otherwise; among chunks at one distance there, which ones take the last places is not
fixed ([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)).

The leg ranks a namespace from stored term counts once the namespace's postings are
complete. Each chunk's count of every word and its length in words are stored when the
chunk is written, and the ranking reads the counts of the query's words alone: no text
and no vector. A namespace whose postings are still being written is ranked from its
chunks' text, and a chunk scores the same either way. A search over several namespaces
ranks each as its postings allow and merges the pages. A query word longer than 128
bytes is dropped: no count is stored for one. Under a filter, and inside the sources
named by `uri_prefix`, the ranking still reads the namespace's counts of the query's
words and keeps the chunks the filter holds
([postings](../architecture/clickhouse.md#postings)).

The answer says what ranked the leg:

| Field                  | Holds                                                                                                                                                                                                                     |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `lexical_methods`      | What ranked the lexical leg: `postings` (stored term counts), `text` (the chunks' text) or both, when the search read namespaces in both states. Empty when no lexical leg ranked (`semantic` mode, `order: recent`).     |
| `tie_shortlisted_legs` | The legs whose chunks of one score at the end of the page outnumbered the rows the ranking read, so the vector read's short list chose which of them the page holds: `lexical`, `keys` or both. Empty when there is none. |

Both fields are on every answer. `postings` says the ranking read the stored counts of
the query's words alone, and `text` that it read the chunks' text. A leg named in
`tie_shortlisted_legs` returned the short list's nearest chunks of that score, which
are the nearest of all of them only when the short list holds every one. The exact-key
leg's score is the number of the query's keys a chunk holds.

A retention TTL that drops chunks leaves their postings until the postings worker
removes them, and a search skips each one it ranks. A search that reads its
last window of ranked postings before the page is full returns the page short and
lists `knowledge: lexical_page_short` in `degraded`
([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)). The note
counts against no provider on `/v1/health`: it is a state of the namespace's postings.

A namespace of at least `knowledge_bm25_prune_min_chunks` live chunks is ranked from the
counts that can reach the page: an exact score of a sample of the chunks bounds the
page's last score, and a word too common to bring a chunk above it alone selects no
chunk. Its counts are read only for the chunks the rarer words bring in, which they
score. The hits are the ones reading every count returns. A word the ranking needs that
holds more than `knowledge_bm25_capped_blocks_max` blocks of 128 counts in a namespace
is read up to that many, below one point of the chunks' order, the same for every word
of the namespace: the page then ranks a sample of the namespace's chunks. That answer
carries `coverage` with the documents leg `partial` (reason `lexical_capped`,
`lexical: capped`, `complete: false`) and lists `knowledge: lexical_capped` in
`degraded`, and so does a `search.query` answer whose knowledge section any such ranking
served. A query whose rarer words bound the page without the common word does not need
it, so the common word does not cap the page
([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)).

A lexical leg needs corpus statistics; a namespace with none yet (or a failed read)
degrades to the vector leg (and, in hybrid mode, the exact-key leg). `loom
lexical-stats-rebuild --org O --namespace N` rebuilds them. A chunk with an empty
context (one an older build wrote) is scored on its text alone until `loom rechunk`
rewrites its document; run `loom lexical-stats-rebuild` after it, since the superseded
chunks stay in the document frequencies until then. Rechunk such documents before
changing the embedding model in Settings → Models & keys too: the provider rebuild
embeds a chunk's stored context and text, and an older chunk's empty context would drop
the context its vector was written with (and a titled document with no text, which has
nothing else to embed, fails the rebuild until it is rechunked).

**The lexical index of a namespace.** Beside its chunks Loom stores each chunk's
postings, the count of each of its words
([postings](../architecture/clickhouse.md#postings)). A worker writes the postings that
are missing and records whether a namespace's are `complete` or still `filling`; a
namespace it has not looked at yet is `none`. The lexical leg ranks a namespace from
its postings once they are `complete` and from chunk text until then. The scores are
the same either way, so the state changes no result; the cost is not, since a ranking
from text reads the text of every rankable chunk of the namespace. A search at a past
time ranks from chunk text. The state is shown in three places:

- `knowledge.inspect` returns it as
  [`postings`](#inspecting-a-namespaces-documents), with the finding
  `lexical_ranks_from_text` on a namespace above 100,000 rankable chunks that a search
  ranks from chunk text.
- `loom lexical-postings-status --org O` prints one line a namespace, the largest
  first; `--namespace N` prints one.
- The dashboard's document inspection shows one line, such as
  `Lexical index: complete, checked 12m ago` or
  `Lexical index: filling, 41% of 1,200,000 chunks`.

```bash
loom lexical-postings-status --org acme
loom lexical-postings-reset --org acme --namespace handbook
```

`loom lexical-postings-reset --org O --namespace N` asks the worker to delete the
namespace's postings and write them again, for a namespace whose postings stay
`filling` or short of its chunks across checks. The command writes the request and
deletes nothing, and is refused without `--namespace`. The worker marks the namespace
`filling`, deletes its postings a minute or more later and writes them again from the
stored chunks, 20,000 chunks a statement. A reset changes no chunk, vector or document,
and search answers throughout with the same results: searches of the namespace rank
from chunk text until the worker has refilled it and found it complete. Beyond those
searches it costs one read of the text of every chunk of the namespace and one write
of its postings. `loom lexical-stats-rebuild` is another command: it recomputes the
document frequencies the ranking uses and writes no postings.

### Shaping a reply

Three fields make a search answer smaller. None of them changes which hits it holds or
their order:

- **`snippet_chars`** (40 to 4,000) cuts each hit's `content` to at most that many
  characters. The window holds the first match of `contains` (a whole identifier under
  `contains_whole`), else the part of the passage that holds the most query words (the
  earliest of equals), else the passage's head. Its ends move inward to whitespace. A cut
  hit carries `snippet_truncated: true`, its `text_range` names the window, and its
  `next` is the `knowledge.get` call that reads the whole passage by `chars`. The
  `discussion` of a meeting or chat hit (its turns, speakers, turn count, offset and
  low-confidence spans) and the authors its `locator` names are those of the window;
  `span_start` and `span_end` keep their offsets in the whole passage. A hit that fits is
  not cut. No embedding call is made.
- **`fields`** keeps only the named hit fields. Every hit also keeps `source_uri`,
  `namespace`, `ref`, `next`, `source_class` and the rest of its label
  (`audience_label`, `machine_authored`, `_meta`), and under `expand` its `linked` and
  `linked_cut`; a result of `live_sources` keeps `id`, `url`, `source` and
  `source_class`. An unknown name answers 422 `VALIDATION_FAILED` with reason
  `unknown_field`, `field` naming the first unknown name sent and `known_fields` the
  names the op serves. The search runs only once every name is known.
- **`format: "table"`** sends the hits as `columns`, `rows` and `constants` in place of
  `results`, and the results of `live_sources` likewise in place of `live.results`.
  `columns` lists the hit fields in first-seen order, a field that holds an object of
  plain values as one `<field>.<key>` column per key, except `metadata`, `properties`
  and `value`, whose keys their writer chose and which stay one cell. `rows` holds one
  array a hit, `null` where the hit lacks the field. `constants` holds the columns present and
  equal on every hit (a value equals only one of its own type, so `1`, `1.0` and `true`
  differ), which `rows` leaves out; with one hit it is empty. An answer with no
  hit keeps `results: []`. The rest of the answer, `coverage` and `cut` among it, stays
  as it is.

Over MCP, the text of a hit copied from outside Loom or read live is fenced in a shaped
answer as in a whole one ([provenance](provenance.md#copied-text-reaching-a-model)):
a projected hit keeps the `source_class` the fence reads, and a table's row is fenced as
the hit it stands for.

The reply budget measures the answer as it is sent, so a `reply_chars` budget holds more
hits when they are shaped. The read receipts and a cut's parked hits are those of the
hits sent, whole.

```bash
loom call knowledge.search --namespace NS query="rollback window" snippet_chars=300 \
  fields=title fields=content fields=text_range format=table
```

The typed results of the SDKs read whole hits under `results`: the Python client's
`knowledge.search` refuses `fields` and `format: "table"` before it sends anything, and
the result types the other SDKs generate do not hold a projected or table answer. Read
one with the SDK's untyped call, such as `agent.call("knowledge.search", ...)` in Python.
`snippet_chars` works with every client; the Python `SearchHit` carries
`snippet_truncated`, `text_range` and `next`.

`knowledge.get` takes `fields` too: the answer keeps the named fields beside `found`,
`source_uri`, `namespace`, `source_class`, what says which answer it is (`replaced_by`,
`your_draft`, `draft`, and on a read at another time `as_recorded`, `since` and
`history_coverage`) and what says which span it holds and how the read continues
(`range`, `complete`, `evidence`, `body_total`, `truncated`, `cut`, `set_changed`), and
with `links` the `graph`, `applied`, `ignored_args` and `namespaces_unread_count`. An
answer whose `fields` leave out `content` covers the whole span in one page, and a
`cut.next` carries the call's `fields`.

### Matching the namespace's glossary

Experimental and off by default. A team writes its documents with terms spelled out
("annual recurring revenue") and asks with its own aliases ("ARR"), so a lexical search
for the alias misses the passage that spells out the term. With `glossary: true`, a
query that names a [governed definition](../concepts/identities-and-namespaces.md#governed-definitions-in-search)
by its term or an alias also returns the passages that hold one of the definition's
other names.

```bash
loom call knowledge.search query="how is ARR computed" glossary:=true \
  'glossary_namespaces:=["finance","sales"]'
```

`glossary_namespaces` lists the namespaces whose definitions are compared, at most 8
(`@me` is the caller's personal collection); empty compares the addressed namespace's
alone. Each must be one the caller may read: one it may not refuses the call with 403,
as [`namespaces`](#searching) does, before anything is searched. The query is matched
against each namespace's definitions as `memory.search` matches them for its term leg,
under the term leg's limits for each, while the ordinary search runs. Every name the
query holds must have the same value in each namespace that defines it; the definition
expanded is the first named in the first namespace that names one.

One more lexical pass then searches the definition's other names under the request's
filters and namespaces, but not `match: "all"`: the passages it looks for lack the name
the query used. It skips a name a definition promoted later took from a copy, and a
name too short for the lexical index. It ranks by the names' words and reuses the
query's vector, so it adds no embedder call. Of its hits, those whose text holds a
whole name and that the ordinary hits do not hold (with `collapse_sections`, no hit of
the same section) are added after the ordinary hits, at most a quarter of `top_k` and at
least one. The answer stays within `top_k`: an added passage fills an empty slot, or
takes the place of the lowest-ranked hit that neither the lexical nor the exact-key leg
matched. A hit that matched the query's words or keys is never displaced, so a page
full of such hits gets nothing added. Each added hit carries the name it holds in
`glossary_name`, a field an ordinary hit does not carry, and keeps the pass's lexical
`score`. An added hit carries no `span`. With `snippet_chars`, a passage is added by its
whole text and cut around the `contains` match, else around the most words of the names
the pass searched. A query is recorded as a
[knowledge gap](#knowledge-gaps) only when the ordinary hits miss it and the glossary
adds nothing.

The answer's `glossary` block says what was done. Each entry of its `definitions` is a
receipt: the `namespace` the definition is shared in, its `memory_key`, the `version` of
its shared copy, the `promotion_event` that wrote it and the `content_sha256` of the
value read. `status` is one of:

| Status      | Meaning                                                                                                                                                                             | Added                                 |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------- |
| `expanded`  | The compared namespaces agree on every name the query holds; `definitions` holds each namespace's copy of the definition expanded. The passages found are added, which may be none. | Up to a quarter of `top_k`, within it |
| `no_match`  | The query names no governed definition.                                                                                                                                             | No                                    |
| `ambiguous` | A name the query holds has different values in two compared namespaces; `definitions` holds each alternative.                                                                       | No                                    |
| `capped`    | A compared namespace holds more than `memory_shared_definitions_max` definitions; one left unread may name it differently.                                                          | No                                    |
| `timed_out` | Matching in a compared namespace ran out of its work bound, or was not done `memory_term_leg_wait_ms` after the ordinary search.                                                    | No                                    |
| `failed`    | Reading a compared namespace's definitions, or the pass over the other names, failed.                                                                                               | No                                    |

The answer under `capped`, `timed_out` or `failed` is the ordinary one; the search does
not fail. Nothing is stored: each search reads the definitions and the caller's grants
as they are then, so a definition promoted again, demoted or no longer governed, or a
revoked grant, changes the next search. The field is not in the MCP tool listing, and a
build that does not know it names it in `ignored_args`.

Two requests are refused with 422, each message naming what to send:

| Code                     | The request                  | Send instead                            |
| ------------------------ | ---------------------------- | --------------------------------------- |
| `GLOSSARY_NEEDS_LEXICAL` | `search_mode` is `semantic`. | `search_mode: "hybrid"` or `"lexical"`. |
| `GLOSSARY_ORDER_RECENT`  | `order` is `recent`.         | `order: "relevance"`, or no `glossary`. |

## Reading a document

Search finds a passage; three other reads cover the rest of the work with a long text:

- **`knowledge.outline`** returns the sections recorded at ingest (`path`, `title`,
  `depth`, `chunk_idxs`, `chars`). With `section_path` (a path from that list) it also
  returns `section_content`, the section's chunks in order, and `include_children`
  folds its subsections in. This is the reader's move with a long document: look at
  the outline, pick the section, read that. A document with no headings reports
  `structured=false`. Each entry also names its section's key and address and the
  [code anchors](#code-anchors) it declares.
- **`knowledge.get`** returns the full stored text. `include_superseded=true` reads a
  deleted or replaced version. `content_sha256` is the hash the document's row stores
  for its title and text, the value `knowledge.dedup_list` groups by. An edit to
  spacing or line breaks alone leaves it unchanged, and so does writing the same title
  and text again. Treat it as opaque: send it back as `if_match_sha256` of a
  [review](./memory/history-and-provenance.md#stewardship) of the document, and compare
  it with no other hash. It is null on a row stored without one. With `lines` or
  `chars` it returns only that span of the text, and past a reply budget it serves the
  text a page at a time ([ranges and pages](#reading-ranges-and-pages)). With `fresh` it
  also reads the document from its source now
  ([fresh reads](#reading-a-document-from-its-source-now)). For an extracted
  file, `extraction` says how much of its text was extracted; `coverage` holds the same
  report and is deprecated, since a later contract makes it the shared coverage block. It
  also answers where the text is changed
  (`text_owner`), one line on how to write it (`write_note`) and the document's open
  marks (`stale_sections`): see
  [reading a document with `knowledge.get`](./living-documents.md#reading-a-document-with-knowledgeget).
- **`knowledge.synthesize`** answers a `task` over up to 50 whole documents: every
  live chunk is read in order in windows of `window_chars` that respect section
  boundaries, each window is noted by the LLM, and the notes are folded into one
  answer with `citations`. `max_windows` (default 64) caps the model calls; a corpus
  needing more sets `truncated`. A citation names chunks the passes read
  (`[source#idx]`, `[source#a-b]`, or a list of them separated by `,` or `;`); a
  citation of anything else (a chunk past `max_windows`, an index that does not exist,
  another document) is removed from `answer` and listed in `unsupported_citations`,
  since following it would read something the answer did not come from.
  `cited_chunks` lists each chunk the kept citations name, with the document
  `revision` the chunk was written as and, for an ingested file, its `locator`. A bracket
  holding anything else, or naming a source with a blank, comma or semicolon, is prose
  and stays as written (of nested brackets, the innermost is read). An answer that is
  empty (no letter or digit) as written or once those citations are removed abstains
  with `abstain_reason="empty_answer"`. A call sent again with the same idempotency key
  runs again and answers from the documents its caller may read at that time.
  With `datasets` (up to four, `source_uri`, `dataset_id` and an `alias`, as
  `knowledge.query` takes them; `source_uris` is then optional), the model reads the
  task and the datasets' schemas and proposes a `knowledge.query` plan, which the
  server checks and runs over every row; the result is a note the answer cites as
  `[knowledge.query#1]`, and `calculations` returns it with its `receipt`. The model
  never writes SQL, and a plan it proposes cannot name another dataset. It abstains
  rather than guesses: `needs_clarification` when a dataset's schema needs an answer
  (`knowledge.dataset_approve`), `ambiguous` when the model would need to ask which
  column, unit, period or relation is meant (`clarification` holds the question), and
  `invalid_plan` when no plan it proposes holds (it is told why once and tries again).
  It needs a real LLM provider.

`memory.ask` also reads knowledge: it runs one hybrid knowledge search over the same
namespace, a collection with the collections inside it, and appends the passages as a
citable block, each named by its namespace when they come from several (per request
`knowledge=false` opts out). It routes a summary-shaped question to
`knowledge.synthesize` when the knowledge search concentrates on a few documents of one
namespace, and reads them there. See [search and ask](./memory/search-and-ask.md).

### Reading an item's links

`knowledge.get` with `links` also answers the document's links in `graph`: the document
as its first node (`hop` 0), each item the walk reaches as a node with the hop it was
first reached at, once however many of its addresses the links name, and each link once
as an edge, however many rows assert it and from whichever end the walk read it.
The dashboard's document view reads the same graph, up to two steps out, in its
**Links** section ([the Documents page](dashboard.md#documents)).

```bash
loom call knowledge.get source_uri=<uri> links.relations=fixes links.direction=out
loom call knowledge.get source_uri=<uri> links.depth:=2 links.limit:=50
```

`links` takes:

- `relations`: 1 to 16 relation names, inverse names or upstream spellings the
  namespace registers; unset follows every relation. A name the namespace does not
  register answers 422 `relation_unknown`, naming the ones it does.
- `direction`: `out` (links from each node), `in` (links to it) or `both`, the default.
- `authority`: `strong`, the default, serves the links a trusted rule states; `all` adds
  the leads, each marked `lead`.
- `depth`: the hops to walk, 1 by default. A depth past
  `knowledge_links_traverse_max_hops` (3 unless an admin changed it) is walked at that
  depth and named in `applied`.
- `limit`: links per node at most, 1 to 20,000. Unset serves every link up to the node
  cap.
- `as_of`: the links as they stood at that time (below).
- `derived`: `true` adds the links the namespace's derived rules compute from the
  document read ([derived links](#derived-links)). Off by default.
- `cursor`: the cursor of a cut's `next`; send the other fields as you first did.

Each edge names `from` and `to` by node address, the `relation` as the node it was read
at reads it (its inverse name for a link to that node), `direction`, `authority`,
`basis` (`declared`, `stated`, `inferred` or `decided`), the `asserters` at the served
authority, the link's `attributes`, its `validity` and the `hop` it was served at. An
edge to an entity address also names `entity`, how the mention of the item it is listed
under resolves for you: the entity records it names (`targets`), `strength` (`strong`,
or `lead` for records it ties between), `outcome` (`exact`, `verified`, `tied`,
`suggested` or `unresolved`) and the `rule` that picked one record when one did
([entity suggestions](entity-graph.md#entity-suggestions)). Each node names its
`address` (read it with `knowledge.get` in its `namespace`), `title`, `kind` (the kind
of source that wrote it, `document`, an entity's kind, or `record` for an agent's finding,
read with `memory.record.query`: [findings as links](memory/writing.md#findings-as-links)),
`namespace`, `source_class` (where its text came from, as a document read names it; left
out for an entity) and `state`: `live`; `revised` when a link that found it names an
older revision of it; `gone` when it is deleted; or `unresolved` for an entity that
resolves to no record, or only to leads. An entity node that one record answers strongly,
whose kind binds a live operation, also names `live`, the call that reads the record's
current state, which only a fetch of the entity with `fresh` runs
([reading an entity](#reading-an-entity)). The node names no namespace: `live.query`
addresses the operation as `<namespace>/<registration>/<operation>`, with the
`entity_record.namespace` that `knowledge.get` of the node's address answers. A node whose
item moved names the address the link holds in `moved_from`. An address is one node: when
the links to one address find items in different namespaces, all of them name the first
live item a link finds in key order (below), else the first deleted one. When the finding
records cannot be read, the answer leaves out every link that has a finding at an end or is
owned by one, and `degraded` names `knowledge: finding_records_unread`.

A link is served only when you read the item that asserts it and the item at its other
end, and the walk goes on only through items you read: nothing is reached through an
item you cannot read. A link you cannot read is left out before anything is counted: a
node's `degree`, a cut's `remaining` and every cursor count only the links you read. A
source's copy the graph shows, or whose link it serves, is checked again before the
answer is sent, and the answer is refused if your access to it has ended. A node's links
come strong first, then newest first; the document's are sorted over its first 20,001
links you read, and any later ones follow in a fixed key order (relation, direction,
then the address key of the other end, a hash rather than the address text), a page of
them naming no `degree`, since it counts from where it starts. The links are read in the
namespaces a [knowledge search](#searching) reads for you; `namespaces_unread_count`
counts those past its namespace cap, whose links were not read. An entity node and a
`gone` one are listed and not walked through.

The walk keeps each read bounded:

- **Hubs.** A node reached before the last hop with more links you read than
  `knowledge_links_hub_degree` (200) is listed with `hub: true`, its `degree` counted up
  to that bound (`degree_bounded`), and not walked through. Its `cut` (reason `hub`)
  names the `next` that walks on from it: a read of that item alone with the hops left,
  asking for the graph alone. The document you read is always walked, whatever its
  degree.
- **Per-node limit.** When `limit` leaves links of a node over, the node carries
  `truncated` and a `cut` with reason `limit`, the links not yet served in `remaining`
  and the `next` call that serves the rest of that node's links. The document's links
  past its first 20,001 are read the same way. A node marked `degree_bounded` stopped
  counting before its links ended, and its cut has no `remaining`.
- **Node cap.** One answer lists at most `knowledge_links_traverse_max_nodes` nodes
  (2,500), the documents read included, and one node reached at least past them, so a
  read of more documents than the cap still walks on. Past it the graph carries `cut`
  with reason `nodes` and a `next` that walks on from where the answer stopped, so each
  node and each link is served once across the pages.
- **Reply budget.** A graph longer than what the reply budget leaves beside the rest of
  the answer, the text keeping at least its smallest page, keeps the documents read and
  the links that fit, and carries `cut` with the budget's reason, `reply_budget` or
  `transport_ceiling` as a cut text does. Its `next` asks for the graph alone,
  `fields: ["source_uri"]`, and reads on from there. When an answer that already asks
  for the graph alone fits no link, the call is refused as too small for its reply
  budget.

Every `next` repeats the call's own `reply_chars`, `include_superseded`,
`include_hidden`, `machine_authored`, `fields` and audience, and, unless it reads another
node alone, its `chars` and `lines`, so the links that follow are read under the same
budget beside the same span of the text; a `next` that asks for the graph alone names
`fields: ["source_uri"]` instead of the call's `fields`.

`as_of` reads the links asserted by that time and not retracted by it, and only those
that held then by their `validity`. Two limits follow from reading the newest version of
each assertion: a link retracted after `as_of` and asserted again later reads from its
new assertion, so it is absent at `as_of`; and a link's attributes are served at their
newest values. `as_of` selects the links that held then, while each node and each end is
resolved as it is now: an item deleted since reads `gone` and is not walked through, and
a moved one shows its current address. A read without `as_of` reads every page at the
time its first page started, so a link asserted or retracted between pages changes no
page.

With `items`, one graph walks from every item at once: each item you may read is a node
at `hop` 0, and a link between two of them is one edge at `hop` 1. A call with `links`
may name up to `knowledge_links_traverse_max_seeds` items (50); more is refused with 422
`limit_exceeded` naming the setting, before anything is read. The documents past
`knowledge_fetch_max_items` are deferred, with a `cut` of reason `cap`, and still seed
the graph. The `cut.next` that reads the deferred documents, whether deferred past
`knowledge_fetch_max_items` or past the reply budget, is the same call with them as its
`items`. The first answer's graph already walked from them, so that `next` leaves
`links` out, unless it names more than `knowledge_fetch_max_items` items: then it keeps
them, so the call is accepted, defers its own rest the same way and walks their links
again. An item that is missing or that you cannot read answers `found: false` in `items`
and is absent from the graph alike. A call that asks for the graph alone reads no
document and answers no `items`.

The graph is kept whatever `fields` names, as are `applied`, `ignored_args` and
`namespaces_unread_count`. A read with `links` whose `fields` name `source_uri` alone,
as a cut graph's `next` does, asks for the graph alone: a read of one live document then
reads no text either, and answers `found`, its address, namespace and source class and
the graph, with no field that describes the text and no draft. Any other `fields` read
the document whole, with every field they name and every answer keeps. So does any
other address, or a read that asks for a draft or reads its source with `fresh`, so its
answer still says what it is: `found: false`, `replaced_by` for a renamed address,
`your_draft` for a document held as a draft. The `cut.next` of a page of the
text sends no `links`. A read with `known_as_of` or `revision` and a catalogue card read
no links and name `links` in `ignored_args`, and a read of several documents names
`links.derived` there. A server a release behind that reads no links, or that reads
links at depth 1 alone and is sent `items`, names `links` in `ignored_args` too
([rolling upgrade](../architecture/links.md#rolling-upgrade)). The SDKs raise their
not-applied error whenever an answer names `links` there, this server's answers
included, and the error holds none of the answer: an SDK caller leaves `links` out of a
read at a past time and of a catalogue card. A deleted document answers no `graph`.

#### Derived links

A derived rule is a relation computed at read from a path of stored relations: "the
issues a change fixes, and their parent issues" is `fixes` followed out, then
`parent_of` followed in. An admin registers one with `namespace.register_ontology`,
`kind: "relation_verb"` and `derived`: its `path` of 1 to
`knowledge_derived_rule_max_path` steps (default 3), each a stored relation with
`direction` `out` or `in`, the last steps after the first optionally `optional` to let
the path end before them; and `project`, a facet field of the linked items to return,
or none.

```bash
loom call namespace.register_ontology kind=relation_verb name=fix_scope \
  'derived:={"path": [{"relation": "fixes", "direction": "out"},
                      {"relation": "parent_of", "direction": "in", "optional": true}],
             "project": "component"}'
loom call knowledge.get source_uri=<uri> links.derived:=true
```

With `links.derived: true`, the graph also holds each item a rule's path reaches from
the document as an edge under the rule's name, with `derived: true`, `via` (the
addresses the path passed), `hop` (its length) and, for a rule that projects a facet,
`projected` with up to 32 of the item's values of it. A path passes only items you may
read, so a derived link never names or goes through one you cannot. `links.relations`
names the rules to walk; unset walks the first 16 by name. A paged read carries the
derived links on its first page, whole: a graph the reply budget cuts leaves out stored
links instead. With `as_of`, the rules walk the links as they stood then, and a
projected facet's values are the item's now. Over MCP the projected values are fenced
as data whatever the item's class, as an edge's attributes are, since the edge keeps no
class of the item that holds them. Nothing is stored: each read computes the
links again, so a changed or deleted link or item changes the next answer. A search's
[link filters](#link-filters) read stored links alone, so one that names a rule matches
none. `graph.derived_warnings` says why a rule answered fewer links than it could, `[]` when
none did: `relation_retired` (a relation of its path is retired), `nodes`, `seeds` or
`hub` (a bound stopped it), `rules_capped`, `rule_unreadable` or `rule_too_long` (its
path is longer than the limit allows now). The dashboard's document view lists the
derived links and these warnings under **Include derived** in its **Links** section
([the Documents page](dashboard.md#documents)). How rules are checked and walked:
[derived rules](../architecture/links.md#derived-rules).

### Reading an entity

`knowledge.get` of an entity address, `entity:<kind>/<key>`, answers the
[entity record](../architecture/entity-identity.md#entity-kinds-and-records) you may read
there and the items that mention it. `loom_fetch` takes the address as its `source_uri`.

```bash
loom call knowledge.get source_uri=entity:service/billing
loom call knowledge.get source_uri=entity:service/billing links.relations=member_of links.direction=out
loom call knowledge.get source_uri=entity:service/billing fresh=true
```

- `entity_record` holds the record's identity alone: `address`, `kind`, `key`, the
  `namespace` that holds it, its display `names`, its identity `attributes`, `state`
  (`live` or `retired`, with `retired_at`), `first_seen` and `last_seen`, the `origin`
  that writes it (`catalog:<source>/<operation>` or `stream:<source>`), the records
  `joined` to it by a verified key or a decision, and `live`. Of the address's records in
  the namespaces of its kind you read, the one last changed is served. When its namespace is another than
  the call's, it is checked as a namespace a call names is: a restricted one leaves its
  audit row, its rules judge the call, and one your request may not read answers as a
  missing address. The namespace counts as one the answer was read from. A name or
  attribute of a [field class](../architecture/sharing.md#field-classes) your access to
  that namespace does not include reads `masked`, as does `joined` when the record's key
  is of such a class, since each joined address holds a key. Over MCP the names and
  attributes are fenced as data, as a catalogue read them from an upstream.
- `live`, when the record's kind binds a live operation
  ([a live binding](#a-live-binding)), is the call that reads the record's current state:
  `registration`, `operation` and `params`, which hold the record's key under the
  binding's parameter and nothing else. Only a read with `fresh` runs it; run it, or
  another operation of the registration, with `live.query` (`loom_query` over MCP), which
  reads under your own access, as the operation `<namespace>/<registration>/<operation>`
  with the record's `namespace`.
- `graph` holds the items that mention the record, read as
  [an item's links](#reading-an-items-links) are, with the record as the node at `hop` 0.
  The default is `relations: ["mentions"]`, `direction: "in"` and `authority: "all"`:
  every mention is stored as a lead, so a strong-only walk finds none. A `links` you send
  replaces the default whole, strong links alone unless it sends `authority: "all"`.
  Every rule of a links read holds: an item you cannot read is absent and counted
  nowhere, and the caps, cuts, cursors and reply budget apply. No derived link is
  computed for a record: a `links.derived` you send is named in `ignored_args`.
- An address no record you may read answers, one of a kind no namespace registers and a
  key no entity address holds (a contact address) answer `found: false`, exactly as a
  missing document does, so no answer tells a record you cannot read from none.
- `lines`, `chars`, `revision`, `known_as_of`, `include_superseded`, `include_turns`,
  `turns_cursor`, `draft`, `draft_id`, `include_hidden` and `explain` are refused with 422
  `entity_option`, the fields sent named in `fields`, before anything is read: a record has
  no text or revisions.
- With `fresh`, the read runs `live` once, under your own access to the record's
  namespace and the operation's audience, within the fetch's fresh deadline, and `fresh`
  holds the rows it read (`rows`, one object per row keyed by column), `rows_cut` true
  when the operation's bound or the reply budget left rows out. `state` is `present`, or
  `unknown` when it read no row, and `changed` is false, since a record has no copy to
  compare. The answer's `source_class` is then `external`. When it does not read,
  `fresh_unavailable` says why: `no_binding` (the kind binds no live operation, or its
  registration or operation is gone or refuses the key), `not_permitted` (you may read the
  record but not run its operation), `rate_limited`, `deadline` or `unavailable` (also a
  call over the operation's cost ceiling). The record is served either way.
- The read stores nothing of the record: no row, and no read receipt, since a record is
  no document. A record held in a restricted namespace leaves that namespace's audit row,
  as a read that names the namespace does. With `fresh`, the live call's audit row names
  the source, its credential mode and the entity's address, and holds no value it read.

With `items`, an entity address is one item: it answers its record in `entity_record`,
its `namespace` the one that holds the record, and with `links` the call's one graph walks
from it as from a document. The records of every entity item are found, and their
namespaces checked, before any item is read, so a rule that refuses the call refuses it
whether the reply budget serves the entity item or defers it. An entity item's own
`lines` and `chars` are refused with 422 `entity_option` before any item is read; the
call's `include_superseded`, `include_hidden` and `explain` apply to its documents alone.
With `fresh`, an entity item counts against `knowledge_fetch_fresh_max_items` as a
document does. A server a release behind answers an entity address as a missing document,
and one that does not run an entity's live call answers `fresh_unavailable`.

`knowledge.add`, `.upsert`, `.bulk_add` and `.ingest` store no new document at an
`entity:<kind>/<key>` address: where no live document is, they answer 422
`VALIDATION_FAILED` with `detail.reason` `entity_address`. A document an earlier release
stored at such an address is still listed, searched, written and deleted, and
`knowledge.get` reads its address as the entity's.

A caller's write stores no document at a `code:closing/` address, where the code plane
keeps a pull request's closing links
([which changes close an issue](code-index/history-and-prs.md#which-changes-close-an-issue)):
`knowledge.add`, `.upsert`, `.bulk_add`, `.ingest`, `.update_metadata`, `.move`,
`.restore`, `.dataset_approve` and a draft's publish there answer 422
`VALIDATION_FAILED` with `detail.reason` `closing_address`, whether or not a document is
live. A source's sync, `instance.import` and Loom's own rewrites are not refused. A
document an import or an earlier release stored at such an address is still listed and
searched; `knowledge.delete` and `.bulk_delete` delete it, and `.dedup_resolve` retires
it.

### Expanding hits with links

`knowledge.search` and `search.query` take `expand.links`: once the answer's hits are
ranked, trimmed and cut, each knowledge hit carries under `linked` the links of its
document you may read, each with the item at its other end.

```bash
loom call search.query query="rotate the signing key" expand.links.authority=all
loom call knowledge.search query="rotate the signing key" expand.links.relations=fixes
```

`expand.links` takes `relations` and `authority` as `links` does, and `limit`, the
linked items per hit, 1 to 100. `knowledge_links_expand_max` (10 by default) serves an
unset `limit` and caps a larger one, which `applied` names; the setting at 0 turns
expansion off. Each hit's relations resolve as `knowledge.get` on it resolves them, in
the namespace the hit is shown in: that namespace's relations resolve `relations`, and a
hit whose namespace does not register one of them carries no linked item. A name that
neither the addressed namespace nor any namespace the search may read registers is
refused before the search runs (422, `relation_unknown`), whichever hits rank, and a
later page of a listing by date checks it again, so a page whose caller no longer reads
the namespace that registers it refuses the same way. Those are the
`namespaces` you name, a collection and the collections inside it, or your fan-out,
for `knowledge.search` with those past its namespace limit, where `sources` may read a
selected source; and the repository a `search.query` code scope adds. When those
registries cannot be read, nothing is refused, the search runs and the leg below is
`unavailable`; when reading them outlasts the search's latency budget, nothing is
refused and the leg is `cut_off` (`deadline`). A `search.query` whose knowledge section
does not run (`sections` without `knowledge`, `reviewed_only`, or a `namespaces` list
you read none of) checks no name, names no clamp and has no such leg. Each entry of
`linked` holds an `edge` and a `node`, in the order `knowledge.get` with the same
`relations` and `authority` serves them: strong first, then newest first. The links of
a page's hits are read in one scope: the one `knowledge.get` addressed to the search's
namespace reads, with the namespace of every hit it expands. A hit can so carry a link
that an item of another such namespace asserts, which `knowledge.get` addressed to the
hit's own namespace does not read (an end user's reads that namespace alone, and
anyone's leaves out a namespace outside their fan-out), and `linked_cut.remaining`
counts it. Otherwise, for a document with at most `knowledge_links_hub_degree` links,
each is as that fetch serves it. `fields` keeps `linked` and `linked_cut` whichever
fields it names, and `format: "table"` sends each as one cell of the hit's row.

A hit with more links than `limit` carries `linked_cut`: reason `limit`, the links not
yet served in `remaining`, and in `next` the `knowledge.get` that reads every link of
the document. A document with more links than `limit` or `knowledge_links_hub_degree`,
whichever is larger, is cut without `remaining`. A hit with no link you may read
carries neither field.

The expansion changes no hit: it moves, adds and drops none, and leaves every score,
cut and count as the search ranked them. A link you cannot read is left out before
anything is counted, as in `knowledge.get`. The answer's coverage has a leg of its own,
`links_expand`, whose `hits` counts the hits the expansion gave linked items. The
expansion runs within what is left of the search's latency budget; past it the leg is
`cut_off` (`deadline`) and no hit is expanded. When the expansion fails, the hits come
as ranked, unexpanded, and the leg is `unavailable`. A search with `known_as_of`
(`search.query`: with `as_of` or `known_as_of`) refuses `expand`: links are read as
they stand now. A server a release behind names `expand` in `ignored_args`. A later
page of a `search.query` listing by date expands the documents it lists past its
cursor as the first page does, with a `links_expand` leg of its own; the parked hits it
serves again carry no linked item. The page's `next` carries the first call's `expand`,
so the `knowledge.get` a reply budget names for a hit's shed linked items reads the same
relations at the same authority.

Under a reply budget (`reply_chars`, or `mcp_reply_max_chars` over MCP), the linked
items are the first thing a cut gives up: before any hit is dropped or clipped, hits
lose their `linked`, the last hit first. Such a hit carries `linked_cut` with reason
`reply_budget`, the links it held counted in `remaining`, and the `knowledge.get` that
reads them in `next`; when the reply still does not fit, the hits lose that
`linked_cut` too. A reply that then fits is not cut, unless it is a page of
[parked hits](../reference/read-envelope.md#parked-continuation) that read only part of
its list: that page is cut as shed and names the rest in `next`. The `links_expand` leg
counts the hits as the expansion served them, before the budget: a hit that lost its
`linked_cut` carries no trace of its links and is still counted there, and
`knowledge.get` with `links` on it reads them.

### Hidden text

A file can hold text its reader never sees: a Word run set hidden, white text on a white
page, an HTML element styled `display:none`, invisible PDF text. An extractor that
declares `hidden_text` (the reference extractor does) checks every DOCX, HTML and PDF
file it extracts and marks such passages by their formatting alone; nothing reads what
they say. Agents never read a marked passage:

- `knowledge.search`, `loom_search` and the context pack leave its chunks out.
- `knowledge.get` serves the text without it, as if the paragraphs around it were
  written next to each other, and says so: `hidden_omitted` counts the passages left out
  and `hidden_note` is the sentence to show. A whole-text write built on that read
  removes them. `lines` and `knowledge.grep` number the lines of that text, and a
  meeting's or chat's turn ranges (`include_turns`) count it: a turn the passage holds
  whole is not listed.
- `knowledge.outline` and `knowledge.synthesize` leave its chunks out and count them in
  `hidden_omitted`; a quote check compares against the text without it, and a list
  preview stops before it.
- `GET /v1/knowledge.download` serves anyone but a person the text without it
  (`X-Loom-Hidden-Omitted: <n>`) and refuses them the original file of a document that
  holds hidden text; a hidden slide or sheet refuses no original.
- The coding plugins' file hook (`memory.for_file`) prints a covering section's text
  without it.
- A line of the [frontmatter](#frontmatter-properties) inside it declares nothing: no
  property, anchor, switch, replaced document or decision, and no repository.
  `knowledge.get` reads `properties`, `rests_on` and the frontmatter's `replaces` from the
  frontmatter of the text it serves, and the record a `knowledge.list` row and
  `property_equals` read is parsed with every such passage blanked. A passage a person
  shows to agents is served by `knowledge.get`, its properties with it, but stays blanked
  in the record, which no reader's choice changes.
- A source profile reads the text without it: no link, mention or facet value comes
  from it, so neither the `links` nor the `facets` of a `knowledge.get` name anything
  only the passage states. The one exception is a
  [machine block](../guides/source-profiles.md#machine-blocks) written as an HTML
  comment outside any passage hidden for another reason, which a profile's block rules
  read though a read leaves the comment out; in an ingested file, only one whose
  paragraph is the comment alone. A key output reads none of a passage, even
  one a person showed to agents, so no chunk holds a key from one. The profile's dry run
  (`knowledge.source.update` with `dry_run`) plans each item the same way, so it lists
  the links, keys and facet values a write would give, but for those of such a comment
  block, which the dry run's text leaves out.

A hidden PowerPoint slide or Excel sheet is not hidden text: it is served, and a hit or a
passage from it is labelled (`hidden: "hidden_slide"`, `"hidden_sheet"`; `loom_search`
prints `[hidden in the original: hidden slide]` under the hit).

A person can read the hidden passages with `include_hidden: true` on `knowledge.get`,
`knowledge.outline`, `knowledge.search`, `knowledge.synthesize` and `knowledge.grep`
(`loom docs cat --include-hidden`, `loom docs grep --include-hidden`; in the Python SDK,
`include_hidden=True` on `get`, `grep` and `search`). `knowledge.get` then lists each one
in `hidden_passages` with its reason, its label, where it sits in the original (`place`)
and its offsets in `content`; a search hit, a grep line and each of the `passages` a
`knowledge.get` at a past time or revision answers say why in `hidden`, and an outline
leads each hidden chunk's text in `section_content` with its label. Only a person's
token over HTTP gets them: an agent's token, and any call over MCP, is refused with 403
`include_hidden_person_only`, since there the text reaches a model. Text a file hides
in a way the extractor cannot judge
(a colour over an image, a style it does not follow) is served as written, and a
document extracted by a service without the capability is not checked:
[`/v1/health`](../operations/monitoring.md) warns about such a route. How the passages
are carried and served is in
[living documents](../architecture/living-documents.md#hidden-text).

A person decides which passages agents read with `knowledge.update_metadata` and
`hidden_visible`: the passage hashes `hidden_passages` lists, `"all_current"` for every
passage the document holds now, or `[]` to show none again. Agents then read the shown
passages, labelled; the others stay out. The choice stays across writes, and applies to a
passage only while the text still holds it. Only a person over HTTP may make it (403
`person_only`, `refused_action: "hidden_visible"`), and `loom call` sends `hidden_visible`
only after asking at a terminal (with no terminal it sends nothing and exits 2); a hash
that is not a passage of the document is refused with 422 `hidden_passage_unknown`. The
dashboard's document page shows a banner over a document that holds hidden text, with the
passages and the buttons that show or hide them.

`knowledge.list` with `holds_hidden_text: true` lists the documents that hold hidden text,
and with `hidden_not_checked: true` the DOCX, HTML and PDF documents no extraction checked.
A row says `holds_hidden_text`, `hidden_checked` (null for text no extraction checks),
`hidden_reviewed_by`, and `hidden_new_since_review` when a passage arrived after the
review; the arrival is audited as `knowledge.hidden_text_new`. `knowledge.inspect` counts
them per namespace in `hidden_text`.

Documents extracted before the extractor checked for hidden text are checked again from
their stored originals with `loom docs recheck-hidden`: without `--apply` it prints how
many are not checked in each namespace, and with it queues one `knowledge.ingest` job with
`recheck_hidden: true` per document. A job publishes the same revision again with the
passages marked, or, when the extracted text differs from the live revision, fails
`text_changed` and changes nothing. A document without a stored original stays not
checked, and one deleted after it was listed is counted as `gone`. A count the server
could not read is said, never printed as zero, and the command then exits 1. With
`--json` it prints one JSON object per namespace, and every other line on standard error.

### Secret screening

Every document write screens its text before anything chunks or embeds it:
`knowledge.add`, `knowledge.upsert`, `knowledge.bulk_add`, an ingest job, a source sync, a
source worker's write, a draft's publish, and a new title or description from
`knowledge.update_metadata`. The screen, in order:

- removes Unicode tag characters, except inside an emoji flag sequence;
- drops the signature parameters (`X-Store-Signature`, `sig`, `token` and the like)
  from each link whose signature the detector reads as a credential, so a stored link
  grants nothing by itself and keeps its path and its other parameters; a link whose
  signature values the detector does not read as a credential, such as a word, a
  template or a value too short for its patterns, is kept as written;
- finds credential-shaped values with the detector memory writes use, keeping a value
  one of the source's allow patterns matches whole;
- applies the policy to each value it finds;
- reads the result again, up to three times, since a masked value can join its
  neighbours into a new shape;
- marks HTML and Markdown comments and elements their markup hides (`hidden`,
  `aria-hidden="true"`, `display:none`, a zero font size or opacity) as
  [hidden text](#hidden-text), with the reasons `markup_comment` and
  `invisible_markup`, and leaves the comment that opens a
  [marker line](#code-anchors) (`<!-- loom:… -->` on a line of its own, outside
  fenced code and the frontmatter) as it is;
- counts bidirectional control characters, which `knowledge.get` answers in
  `bidi_controls` and the dashboard notes under the document.

The policy is one of:

| Policy   | What the stored text holds                               | The value                                                                                        |
| -------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `redact` | `[secret removed: <kind>]`                               | dropped                                                                                          |
| `hold`   | `[secret held: <kind> <ref>]`, in a chunk never embedded | sealed in `knowledge_held_items`, keyed by an HMAC under the deployment's hold key, out of reads |
| `refuse` | nothing: the write is refused                            | not stored                                                                                       |

A title, a description, and an uploaded file's table cells, column names and the
headings of the section path each chunk carries into its context, metadata and embedding
have no hidden form: a value in one is masked under every policy, `refuse` included, and
the write goes on; a value the source's allow patterns match whole is kept there too. An
uploaded file's heading block is masked where `hold` would hold it. A write held as a
draft masks the values its policy holds, so a draft keeps no held value. A refused write
answers 422 `SECRET_REFUSED` with the kinds it found in `detail.kinds`, and for
`knowledge.bulk_add` the entry in `detail.entry`; a source worker's put answers 422
`VALIDATION_FAILED` with `reason: "secret_refused"` and the kinds, which every worker
build counts against that one document; an ingest job fails `secret_refused`. A held
placeholder is a hidden passage with the reason `secret_held` that agents never read and
no person shows to them (`hidden_visible` refuses it with 422 `hidden_passage_unknown`);
a search hit counts in `hidden_spans` the passages of its document that reads leave out
and the tag-character runs the write removed. In an uploaded file, a block that holds a
comment or a hidden element is left out of agent reads whole, as its chunk is. When the
screen masks or holds a value or drops a link's signature, the write keeps no uploaded
original, since its bytes still hold what the text no longer does.

`<ref>` is eight hex characters of a hash of the value's key and the document's address,
which name its held row and no value: the same value has another `<ref>` in every other
document, so no placeholder links two documents' values. A later revision whose text
keeps the placeholder, such as a speaker erasure's rewrite or a rechunk, keeps the held
value, its preview cut again from the new text, and `knowledge.move` takes the held values
to where the document goes; a held value whose placeholder the text no longer holds is
deleted with its sealed copy and preview.
The held rows of a write whose document row does not land are taken back with it.

`knowledge_secret_policy_default` (default `redact`, changed at runtime) is the policy of
every write that names no source. A namespace admin sets one source's policy with
`knowledge.source.update` and `secret_policy` (`redact`, `hold`, `refuse`, or `''` for
the deployment default), and its allow patterns with `secret_allow_patterns`, RE2
patterns for identifiers that look like credentials and are not (at most 50, each at
most 200 characters; `[]` clears them). Both are sent with no other change, over HTTP
only, and in the dashboard from the source's Privacy and retention… dialog.
`knowledge.source.inspect` and `knowledge.source.list` answer `secret_policy` and
`secret_allow_pattern_count`, never the patterns, and `loom sources show` prints them. A
sync turn counts in `secrets_masked` and `secrets_held` the values of the documents it
stores, a link that lost a credential's signature as one masked value and none for an
item it writes again unchanged, and in `documents_refused` the items its policy refuses;
a refused item is given up on its revision, as any write the store refuses, and tried
again when it changes. The server's own sync turns fill these three; a source worker's
turn reports the counts the worker sends, in which a put the policy refuses is a failed
document. A speaker erasure's rewrite, `loom rechunk`,
`knowledge.update_metadata` with `reindex=true`, a hidden-text recheck and
`loom instance import` screen a document under the policy of the source its `source:` tag
names, its allow patterns included, and mask where that policy refuses: they move or cut
text the deployment already stores. A recheck screens the text it extracts again before
it compares it with the stored text. The metric `loom.knowledge.secrets` counts by
`action` each value a stored revision masked or held, a source worker's included, each
refusal and each detector error, and each held value a namespace admin released or
purged.

Until every replica runs the build that added the screen, `hold` masks as `redact` does,
a detector error refuses the write with 503 `OVERLOADED` (`reason: "screen_failed"`,
retried: a sync tries the item again on its next pass, and the write holds the text once
every replica can), and a policy change answers 503 `OVERLOADED`
(`reason: "rollout_incomplete"`). Held values are erased with their
document, and `loom secrets reseal` reseals them and the hold key. Both are sealed under
the sealing root, so with none set a write that would hold a value answers 422
`NO_ROOT_SECRET`.

#### Held values

A namespace admin lists the values a source's documents hold, and releases or purges each
one, with `knowledge.source.held`: on the dashboard's Document sources page, from a
source's **Held (N)** link (shown while `knowledge.source.list` answers a `held_now`
above 0, "Held (200+)" past 200), or with `loom sources held --namespace <ns> --name
<source>`. Over HTTP only; MCP does not serve it.

- `action: "list"` (the default) answers up to 200 `items` and a `next_cursor` for the
  next page. An item names its document (`source_uri`, `title`), the value's `kind`, the
  `revision` and chunk that hold its placeholder, when it was held, and a `preview`:
  about 300 characters around the placeholder, with every other credential-shaped value
  masked. Only the values of each document's live revision are listed. One call reads at
  most five pages of stored rows, so a source whose rows are mostly left out can answer
  fewer items, or none, with a `next_cursor`; the cursor's position is sealed and names
  no document. On a mirrored source the list holds what the admin may read when it is
  sent, and a list that held a document's values, sent again with the same idempotency
  key, reads again.
- `action: "release"` with `item_id` stores the decision, then rewrites the document's
  head with the value where each placeholder stood. The new revision is cut and embedded
  as any other, so a search finds its words, and a later copy of the same value in the
  same document stays released.
- `action: "purge"` with `item_id` stores the decision and empties the sealed value,
  rewrites the head with `[secret removed: <kind>]` in place of each placeholder, then
  deletes every version of the document below that rewrite (its chunks, postings,
  parses, turns and originals) and the older versions of the value's row. The purge is a
  removal the governance journal records first. A later copy of the same value in the
  same document is masked. A purge of a document a legal hold covers is refused before
  its confirm, with 423 `LEGAL_HOLD` as `knowledge.delete` answers, and 503
  `HOLDS_UNREADABLE` when the holds cannot be read; nothing is written. A release is
  not refused, since it deletes nothing.

A decision outlives every purge of the document's older versions, a purge's own, an
erasure's or an attribution opt-out's included: its row moves up to the oldest revision
the purge keeps, without the sealed value or the preview.

A release or a purge without `confirm` equal to `item_id` changes nothing and answers 422
`CONFIRM_REQUIRED` with the source, the document, the kind, when the value was held and
the action; `loom sources held --release <id>` prints that, asks on a terminal, and
otherwise prints the command that confirms. On a mirrored source that refusal names the
document's title and address, and a purge's `LEGAL_HOLD` refusal names its address, so
each is checked against the admin's access to the document before it is sent, as the
list is. When another write took the document since
the list, the answer has `rewritten: false` and the document's next write applies the
decision, whichever writer stores it: a sync, a push or an upload.
A repeated release or purge stores no new decision and finishes what an interrupted one
left: the rewrite, and for a purge the deletion of older versions. A release of a purged
value, or a purge of a released one, is refused (422, `reason` `held_item_purged` or
`held_item_released`). An unknown id, and on
a mirrored source a value of a document the admin may not read, answer 404 alike; a
mirrored source's list leaves out such values with no count, and `held_now` is null for
it. A value that cannot be opened, because the secret it was sealed under is not set,
answers 503 `BACKEND_UNAVAILABLE` with `reason: "sealing_unavailable"`, `retryable:
false` and no retry hint; nothing is written. Until every replica screens, the op answers
503 `OVERLOADED` (`reason: "rollout_incomplete"`). A release or a purge waits longer, until
every replica runs the build whose purge of older versions keeps a decision: an older
build's purge deletes it.
Where a [field class](../architecture/sharing.md#field-classes) of the namespace is
hidden from the request, the list and a release or a purge without its `confirm` are
refused 403 `field_class_not_granted`, as they mask no title and no preview; one sent
with its `confirm` is not refused this way.

Each confirmed release and purge writes one `knowledge.source.held` audit row with the
source, the action, the item id, the state and the revision once its decision is stored,
also when the rewrite or the purge after it fails, with the revision it reached; a purge
also writes a `knowledge.document.purged` row (`purge_cause` `held_purge`,
`older_versions: true`). A list writes none. The audit row's actor is the only record of
who decided: the held row stores no person.

## Browsing documents like files

Addresses read as paths: `knowledge.list` with `delimiter` lists one folder of a
namespace's documents, `knowledge.get` with `lines` reads a range of one document's lines,
and `knowledge.grep` finds the lines that hold a string or match a regex. `loom docs`
does the same [from a terminal](#from-a-terminal).

### Listing a folder

`knowledge.list` with `delimiter: "/"` and one `uri_prefix` lists that folder:

- `rows` holds the documents directly under the prefix, whose address holds no `/` after
  it, the slashes of a scheme start aside. Each is the row a list by time answers for the
  document, `fields` included.
- `prefixes` holds each next segment as `{namespace, prefix, documents}`: `prefix` is the
  listed prefix plus the next segment of an address, ending in `/`, and `documents`
  counts the documents under it, at any depth, that the request's filters keep. Send a
  `prefix` back as `uri_prefix` to list it.
- Both are in path order: by namespace, then by address, comparing bytes. `limit`
  (default 50, at most 500) counts rows and prefixes together, and `next_cursor`
  continues after the page's last entry; the documents under a prefix are all behind it.

No `uri_prefix` lists the top. A prefix matches the start of an address, not a whole
segment: `docs/adr` lists `docs/adr/` and `docs/adrs/` as prefixes and `docs/adr.md` as a
row. A document whose address is the prefix itself is a row of that listing.

```bash
loom call knowledge.list delimiter=/ 'uri_prefix:=["docs/"]' limit=2
```

With the documents `docs/adr/0001.md`, `docs/adr/0002.md`, `docs/adr/drafts/a.md`,
`docs/adr/drafts/b.md`, `docs/adr0.md` and `docs/other.md` in one namespace:

| Request                             | `prefixes`             | `rows`                                 |
| ----------------------------------- | ---------------------- | -------------------------------------- |
| `uri_prefix: ["docs/adr/"]`         | `docs/adr/drafts/` (2) | `docs/adr/0001.md`, `docs/adr/0002.md` |
| `uri_prefix: ["docs/"]`, `limit: 2` | `docs/adr/` (4)        | `docs/adr0.md`, and a `next_cursor`    |
| the same, with that cursor          |                        | `docs/other.md`                        |

`docs/adr/` sorts before `docs/adr0.md` because `/` is the byte below `0`.

An address that starts with a scheme keeps the scheme, its `:` and the slashes right
after it in its first segment, so the `//` of `doc://kb/policy.md` names no folder of
its own: the top lists it under the prefix `doc://kb/`, and `file:///srv/runbook.md`
under `file:///srv/`. A prefix that ends inside the scheme or its slashes (`doc:`,
`doc:/`, `doc://`) lists the same prefixes. A scheme is an ASCII letter followed by any
number of ASCII letters, digits, `+`, `.` or `-`, at the start of the address. Every other
`/` ends a segment, an empty one too: `docs/` lists `docs//x.md` under the prefix
`docs//`. An address with no `/` after its scheme's slashes, such as
`https://example.com`, is a row of the top.

- **Filters.** The tag, date, namespace and `include_superseded` filters combine with
  `delimiter`, and narrow the counts too. A filter that orders the list another way or
  selects documents by their [properties](#frontmatter-properties) does not: `delimiter`
  with `order: "recent"` answers 422 `VALIDATION_FAILED` with
  `reason: "filter_combination"` and `fields: ["delimiter", "order"]`, with
  `property_equals` the same with `fields: ["delimiter", "property_equals"]`, and two or
  more prefixes the same with `fields: ["delimiter", "uri_prefix"]`. An `order` sent as
  its default combines.
- **The cursor** holds for the same prefix and namespaces. The `next_cursor` of a list by
  time sent with `delimiter` answers 422 `CURSOR_ORDER_CHANGED`: start again without a
  cursor.
- **What a folder holds.** The namespaces' own documents. Copies of a source that admits
  each reader separately ([who reads a source's copies](#who-reads-a-sources-copies)) are
  listed only by a list by time, and copies of an assigned source nobody verified within
  the bound are left out of rows and counts, as from every list.
- **Cost.** One statement reads the key columns of the documents under the prefix after
  the cursor, about 90 bytes a document and never their text; the page's rows are then
  read by address, with their chunk counts.

### Reading ranges and pages

`knowledge.get` with `lines: {start, end}` answers in `content` lines `start` to `end` of
the text, joined by `\n`. Lines are counted from 1 and split at each line feed: a
carriage return before a line feed belongs to the line break, a text that ends with a line
break has no empty last line, and an empty text has none. An `end` past the last line
stops there; a `start` past it answers `content: ""`, still `found: true`.

With `chars: {start, end}` it answers characters `start` to `end` of the text: offsets
count Unicode code points from 0, `end` is excluded, and a missing `end` reads to the end
of the text. A span past the end stops there. `chars` and `lines` are not sent together.

```bash
loom call knowledge.get source_uri=docs/runbook.md 'lines:={"start": 1, "end": 40}'
loom call knowledge.get source_uri=docs/runbook.md 'chars:={"start": 100, "end": 200}'
```

Every answer that finds the document says what it served:

- `body_total` and `line_count`: the characters and lines of the whole text the read
  serves from (without the passages the original hid, or with them under
  `include_hidden`).
- `range`: where `content` lies in that text, as `char_start` and `char_end` with
  `line_start` and `line_end`, lines from 1 and both included; the lines are null for a
  span that holds no character.
- `complete`: true when the pages read so far cover the whole text of one version: the
  span starts at 0, this page ends at `body_total` and every page read the same text.
  `evidence` says `complete` or `partial` beside it.
- `revision` and `content_sha256` stay the whole document's, so never write a range back
  as the whole text.

A search hit's `text_range` points into the same text: `chars` from its `char_start` to
its `char_end` answers the hit's `content`.

**Pages.** A call with a reply budget (its own `reply_chars`, the connection's
`?reply_chars=`, or over MCP `mcp_reply_max_chars`) that asks for more text than the
budget holds gets the first page: `truncated: true` and a `cut` whose `next` is the call
that reads on. Send `cut.next` as given, with no change, until an answer has none; the
pages' `content` joins, with nothing between, to the `content` of one read with no
budget, and the last page of a whole read says `complete: true`. A page ends after a line
break where it can, and never between a carriage return and its line feed; a page of
`lines` holds whole lines unless one line alone is longer than the budget. If the
document changes between two pages, the later pages say `set_changed: true` and
`complete: false`: the pages do not join, so read it again. A page with `truncated: true`,
no `cut.next` and no `range` ends the read short: the transport cut the text of an answer
that still did not fit, names no continuation or `cut.remaining`, leaves out the `range`,
`hidden_passages` and `bidi_controls` it no longer holds and says `complete: false`. When
the transport cuts one of the answer's lists instead, `cut.dropped` counts the entries
left out and the page's text, `range`, `cut.next` and `complete` stay as they were. An HTTP call that sends no `reply_chars` gets the whole span in one
answer. A budget that leaves a page less than 256 characters of room, as the reply
escapes the text, is refused with `reason: "reply_budget_too_small"` and the least budget
that serves a page, unless the rest of the span fits in that room.

```bash
loom docs cat docs/runbook.md --chars 100:200
loom docs cat docs/runbook.md --reply-chars 20000 --json
```

`loom docs cat --reply-chars N` reads the text in answers of at most N characters,
following each `cut.next`, and prints the pages in order with nothing between; with
`--json` it prints one array of the page answers. `--chars A:B` (`A:` to the end) prints
that span. Neither takes `--lines`, `-n` or `--turns`. A read that stops short (a page
cut with no `cut.next` and no `range`, a document that changed between two pages, a
continuation the server does not support) prints what it read, names the character it
stopped at on standard error and exits 2.

- A range that ends before it starts answers 422: `reason: "bad_lines"` for `lines`,
  `"bad_chars"` for `chars`. `chars` with `lines` answers `"chars_with_lines"`, and with
  `include_turns` `"include_turns_with_chars"`, since turn ranges count the whole text.
- A range reads the document as it is now: with `revision` or `known_as_of` it answers
  422 `PAST_TIME_UNSUPPORTED`. It reads a mirrored copy the caller is admitted to, and a
  deleted version with `include_superseded`.
- `cut.next` continues by `reply_offset` and `reply_set`, which only a `cut.next` sends;
  a `reply_item_offset` above 0 answers `"bad_resume"`.

The Python client takes `knowledge.list(uri_prefix=["docs/"], delimiter="/")`,
`knowledge.get(source_uri, lines=(1, 40))` and `knowledge.get(source_uri, chars=(100,
200), reply_chars=20000)`, which returns one page; `knowledge.get_pages(source_uri,
reply_chars=20000)` yields every page, following each `cut.next`. Each raises
`NotAppliedError` when the server that answered does not know the field, or a page's
continuation, as a server a release behind answers
([rolling upgrades](../architecture/rolling-upgrades.md)).

### Several documents in one call

`knowledge.get` with `items` reads several documents in one call, each named by its
`source_uri` and, when it lies in another namespace than the call's, its `namespace`. An
item may take its own `lines` or `chars`; every item reads the document as it is now,
with the call's `include_hidden`, `include_superseded` and `fields`. The answer's `items`
hold one answer per document in the order named, each with the fields a read of one
document answers, the `namespace` it was read in and `deferred: false`; beside them the
answer holds `found` (true when any item was found), `source_uri: ""`, `truncated` and
`cut`.

```bash
loom call knowledge.get 'items:=[{"source_uri": "docs/runbook.md"}, {"source_uri": "faq.md", "namespace": "support", "lines": {"start": 1, "end": 40}}]'
loom docs cat docs/runbook.md knowledge:support/faq.md
```

- **Each item is authorized alone.** An item in a namespace you cannot read, a mirror's
  namespace among them, answers `found: false` exactly as an address that holds no
  document does, and is not read: the answer never tells the two apart. Each other
  namespace you read leaves what a call that names it leaves, before any item is read:
  one `namespace.restricted_access` audit row when it is
  [restricted](../architecture/security.md#restricted-namespaces), and the judgement of
  its [history policies](tasks-and-decisions.md#history-policies), where a rule that
  denies `knowledge.get` refuses the whole call with 403 `POLICY_FORBIDDEN`.
- **A count bound.** A call names at most `knowledge_fetch_max_items` documents (20 by
  default, 1 to 200), a [live setting](../reference/configuration.md) changed with
  `loom settings set knowledge_fetch_max_items 50`. More is refused with 422
  `reason: "limit_exceeded"`, naming `field: "items"`, the setting, its `limit` and what
  was `sent`.
- **Past the reply budget.** Under a reply budget the documents are served in order while
  they fit; the rest answer `deferred: true` with their address alone (`found: null`),
  and the answer's `cut.next` is the call that reads them, with `cut.remaining` counting
  them. The first document is served whole or, when its text is longer than the budget,
  a page of it, whose own `cut.next` reads on as for a read of one document. A budget too
  small for the first document, or a page of it, beside the rest is refused with
  `reason: "reply_budget_too_small"`, naming the least budget that serves it and offering
  to narrow by `items` (fewer, or each with its own range) or `fields`. Over MCP a
  document copied from outside Loom is measured as MCP sends it, its text fenced, so
  fewer such documents fit a budget than over HTTP.
- **Refused together.** `items` with `source_uri`, `lines`, `chars`, `known_as_of`,
  `revision`, `include_turns`, `turns_cursor`, `draft`, `draft_id`, `reply_offset`,
  `reply_set` or `reply_unit` answers 422 `reason: "items_with_source_uri"`, its
  `fields` naming the ones sent; a call with neither `source_uri` nor `items` answers
  `reason: "source_uri_required"`. An item's range, and `include_superseded` or
  `include_hidden` beside an item that addresses a [catalogue card](#catalogue-hits) the
  reader is shown, are refused as a read of one document refuses them, before any read.
  `links` is not refused: one graph walks from every item
  ([links](#reading-an-items-links)), and a `links.derived` sent is named in
  `ignored_args`.
- **Read receipts** name the documents an answer served, never a deferred one.

`loom docs cat` with several addresses reads them in one call and prints each document
under a `==> <address> <==` line; `--json` prints one array of the documents' answers. It
reads every document to its end, following `cut.next` while documents are deferred, then
each page of a document served a page at a time. A document that was not found is named
on standard error, with `--json` too. One whose pages read two versions of its text or
whose text was cut with no `cut.next` is printed as read and named with where it stopped,
and one left deferred with no `cut.next` is named as stopped where its range starts. Any
of them makes `cat` exit 2, as with one address; it exits 1 when no document holds a line
in the range. The addresses are read in one org, so a file of a checkout whose repository
is in another org than the other addresses is refused. The Python client's
`knowledge.get_many(items)` reads the same way and returns one answer whose items each
hold a whole document, or the whole range asked, with the notes (`degraded`,
`ignored_args`) of every answer it read; an item left deferred with no `cut.next` stays
`deferred: true`, and the answer then says `truncated: true`. `get` keeps reading one. A
server a release behind refuses `items` with a 422, as it needs `source_uri` ([rolling
upgrades](../architecture/rolling-upgrades.md)).

### Reading a document from its source now

`knowledge.get` with `fresh: true` serves the stored copy and also reads the document from
the source that synced it, now, through the source's own credential, as a
[fresh read](../architecture/live-broker.md#fresh-reads) does. Each document served
answers one of two fields beside its copy:

- **`fresh`**: what the source holds now. `read_at` is when it was read, `changed` says
  whether the document differs from the copy, `state` is `present`, `gone` (deleted or
  archived upstream), `moved` (out of the source's scope) or `no_access` (the source's
  credential can no longer open it), with the source's `revision`, `source_modified_at`,
  `status`, `title` and `permalink`. It holds no text: a document's text is served only
  as the [secret screen](#secret-screening) of its write stored it, and the sync a
  changed document asks for stores its new text that way. A copy written without a
  revision is compared with its source by the hash of the source's text, which is never
  served. The title is masked as a write masks a title, the link is served only when a
  stored link would be, and the whole field takes at most 1,024 characters of the reply:
  past that, the link, then the revision and the status, are left out while the rest
  does not fit without the title, and the title is cut to the room left. Over MCP the
  `fresh` revision, title and link of a copied document are fenced as its other
  [copied text](provenance.md#copied-text-reaching-a-model) is, the link exactly as
  written, and the 1,024 characters hold their fences.
- **`fresh_unavailable`**: why the source was not read, the copy being served as stored:
  `no_binding` for a document no source sync wrote (an upload, an agent's write, a
  catalogue card), one whose source has no reader for it, or a shared source's mirrored
  copy whose reader reads no access list, `rate_limited` when the source's budget or the
  upstream held the call, `deadline`, `unavailable`, `not_permitted` (a connected source
  whose owner no longer has standing, such as an account removed, disabled or
  deprovisioned through SCIM, or a revoked sign-in; a connected source read other than in
  its owner's own sign-in session or under their personal agent token with live accounts
  on; or a mirrored copy or a connected source's copy read for an audience other than the
  caller or the person it reads as) or `excluded` (an exclusion rule of the source removes
  the copy).

```bash
loom call knowledge.get --namespace team-docs source_uri=https://docs.example.com/d/plan \
  fresh:=true
loom docs cat https://docs.example.com/d/plan --fresh
```

- **Authorized first.** A document is read from its source only once the copy is
  authorized: a read of a namespace you cannot read is refused as it is without `fresh`,
  and an item there, or a mirrored copy its access list keeps from you, answers
  `found: false` as a missing address does, with no read of its source and no `live.leg`
  row.
  A mirrored copy whose upstream permissions no longer admit you answers `found: false`
  too, exactly as an address that holds no document, with no read receipt. One whose
  current access the source shows neither way (a withheld list, access evidence that
  cannot be read, or a shared source's own credential refused the item) is served as
  stored with `fresh_unavailable: "unavailable"`. A copy any reader of the namespace
  reads, whose source's own credential lost access, is served with
  `fresh.state: "no_access"`.
- **Never stored.** Nothing the source returns of the document is written: not the copy,
  not a cache, not the request ledger, which counts each outcome alone (`out_fresh`). A
  document found changed, gone or moved asks its source's sync to run. Each source read
  leaves one `live.leg` row in the audit log naming the source, its credential mode and,
  outside private work, the document's address
  ([live broker](../architecture/live-broker.md#spans-and-audit-rows)); a document with
  no binding leaves none.
- **Once a document.** Under a reply budget, the first page answers `fresh`; its
  `cut.next` reads the rest of the stored copy without reading the source again.
- **A count bound.** A call reads at most `knowledge_fetch_fresh_max_items` documents from
  their sources (10 by default, 1 to 50), a [live setting](../reference/configuration.md).
  More, counting a read of one document as one and a read of several by its `items`, is
  refused with 422 `reason: "limit_exceeded"`, naming `field: "fresh"`, the setting, its
  `limit` and what was `sent`. `fresh` with `known_as_of` or `revision` is refused with
  `PAST_TIME_UNSUPPORTED`.
- **With `items`**, only the documents the answer serves are read from their sources,
  all at once; a deferred one is read by the answer's `cut.next`, which carries `fresh`.
  Each served document holds 1,024 characters of the reply budget for its fresh answer.
- **Bounded in time.** Each source read stops at `knowledge_live_search_timeout_s`, or
  sooner when the op's latency budget for a read with `fresh` runs out, and then answers
  `fresh_unavailable: "deadline"`.
- **A GitHub issue** is read by its own lookup through the source's App installation,
  which answers its state, `#<number> <title>`, link and revision. A deleted issue reads
  `gone` and one transferred to another repository `moved`; a repository no sync of the
  source has listed yet, and a private one no person's statement covers, read
  `no_access` with nothing sent, and a pull request reads `unknown` with nothing sent,
  since its sync and the revalidation of the open ones read it again. The installation's
  token, minted from the App's key, is kept in the server's memory for up to 30 minutes
  and dropped when GitHub refuses it
  ([a GitHub source](../architecture/document-sources.md#a-github-source)).

The Python client's `knowledge.get`, `knowledge.get_many` and `knowledge.get_pages` send
it with `fresh=True`, and `loom docs cat --fresh` prints, after the text, one line per
document on standard error: `<address>: fresh: read <time>, changed`, or for an entity
address `<address>: fresh: read <time>, rows: 2`, which ends `, more left out` when rows
were cut; `--json` prints the rows. A server a release behind serves the copy alone and
names `fresh` in `ignored_args`, which the clients raise as not applied
([rolling upgrades](../architecture/rolling-upgrades.md)).

### Grepping lines

`knowledge.grep` answers every line of the namespace's documents that holds `pattern`, as
`{namespace, source_uri, line, text}` in path order, then line order. Lines are numbered
as `knowledge.get` `lines` numbers them, so line N of a hit is line N of a range read.

```bash
loom call knowledge.grep pattern='token_ttl' 'uri_prefix:=["docs/"]'
loom call knowledge.grep mode=regex pattern='^## (Auth|Tokens)' ignore_case:=true context:=2
```

- **Modes.** `literal` (the default) matches `pattern` as written, so `.` and `(` are
  plain characters; `mode: "regex"` reads it as RE2, which has no backreferences or
  lookaround. `ignore_case` folds case as RE2 does, in both modes. A pattern holds at most
  500 characters. A regex RE2 refuses, and a literal that holds a line break, answer 422
  `reason: "bad_pattern"` with RE2's message; where RE2 names the refused fragment, the
  answer adds it as `refused` and where it stands in the pattern as `position`.
- **One line at a time.** A line never holds its line break, and a carriage return before
  a line feed is not part of the line. `^` and `$`, and `\A` and `\z`, are a line's start
  and end.
- **Context.** `context` (0 to 3) adds the lines before and after each match in
  `context_before` and `context_after`. A line is returned once per answer: the lines
  before a match start after the last line the answer already returned, and the lines
  after it stop before the next match. A line longer than 500 characters is cut around
  its match, with `…` on each side that was cut.
- **Scope.** `uri_prefix` (up to 8) keeps the documents whose address starts with one of
  them, and `namespaces` adds more namespaces, each checked as a read. Titles,
  descriptions and tags are not searched, only the text.
- **Pages.** `limit` (default 100, at most 1,000) counts matching lines. An answer with
  `truncated: true` goes on from `next_cursor`, sent as `cursor` with the same `pattern`,
  `mode`, `ignore_case`, `uri_prefix` and `namespaces` (`context` and `limit` may change);
  a cursor of another request answers 422. A call also stops between documents once it
  has read 512 MiB of text, scanned 64 MiB of matching text or run for about 2 seconds,
  so a page can be empty and still truncated. `scanned_documents` counts the documents a
  call examined.
- **What is read.** The namespaces' own live documents, as a folder listing reads them:
  copies of an assigned source nobody verified within the bound are left out, and copies
  of a source that admits each reader separately are searched by
  [`loom_search`](./unified-search.md) only. A document is read as it is now, right after
  the caller's own write.
- **Load.** Each server process runs 4 grep calls at once, 2 of them for one organization.
  Past that a call answers 503 `OVERLOADED` (`reason: "grep_busy"`) or 429 `RATE_LIMITED`
  (`reason: "grep_org_busy"`), each with `retry_after_s`.

The Python client takes `knowledge.grep(pattern, mode="regex", uri_prefix=["docs/"])`, one
page a call; a server a release behind has no such op and answers `NotFound`.

### From a terminal

`loom docs` reads a server's documents as files with the session `loom login` stored, from
any terminal; `loom knowledge`, in the server package, manages their sources and schema
checks.

```bash
loom docs ls docs/adr/
loom docs cat docs/adr/0001.md --lines 10:40 -n
loom docs grep -i -C 2 'token validation' docs/
loom docs search 'token validation' --folder docs/ --top-k 5
```

- `loom docs ls [<prefix>]` prints a folder's entries in path order, one address a line,
  a subfolder ending in `/`; `-l` adds a subfolder's document count, or for a document
  four tab-separated columns after the address: the time Loom wrote it, the title, the
  source's date and the source's link, one empty for what the document lacks. `--tag`
  (any one) or `--all-tags` (every one), `--no-tag`, `--since` and `--until` keep the
  documents that pass, a day read in UTC, and a subfolder counts those.
  `--order ingested|recent` lists every document under the folder, at any depth, newest
  first, with no subfolder.
- `loom docs search <query>` prints the passages that answer the query, best first, each
  hit a block (the address, date and title; where the passage sits, when the item was
  created at its source, where a copy was synced from and its source's grade unless
  `unrated`; its first lines), then a `ranked by:` line. It takes `--top-k` (5 by
  default), `--folder`, `--exact` with `--whole` (the text only as a whole identifier),
  `--source` (repeatable), `--tag` or `--all-tags`, `--since`, `--until`,
  `--date modified|created` (the date the two compare), `--order relevance|recent` with
  `more: --cursor <cursor>` on a page ordered by date,
  `--machine-authored demote|include|exclude` for the passages bots and agents wrote,
  and `--explain`, and any other field of `knowledge.search` as `name=value` after the
  query. `--namespace docs,docs-internal` searches those namespaces alone: the search acts
  in the first and sends the others as `namespaces` (`--namespace docs,` sends `docs`), so
  a `namespaces=` token beside the list is refused. When the answer's coverage is not
  complete, its gaps and its sentence go to stderr, with `--json` too. It exits 0 when a
  passage was printed, 1 when none matched and 2 when the search could not run.
- `loom docs cat <address>` prints a document as stored; `--lines A:B` (or `A:` to the
  end, or `A` alone) prints a range, and `-n` prints each line as `path:line:text`.
  [Several addresses](#several-documents-in-one-call) are read in one call, each under a
  `==> <address> <==` line, and `cat` exits 2 when one of them was not found, as for one.
- `loom docs grep <pattern> [<prefix> ...]` prints each matching line as
  `path:line:text`, `-E` reads the pattern as RE2, `-i` ignores case, and `-C N` prints
  context lines as `path-line-text` with `--` between groups that do not touch. It
  follows the cursors up to `--limit` lines (10,000 by default).
- `--in NS ...` reads more namespaces, as does a comma-separated `--namespace`
  (`--namespace docs,docs-internal`), which acts in its first name. `ls`, `grep`,
  `covering` and `search` take such a list, each name stripped and a repeat read once;
  every other command takes one name. A path is then `knowledge:<namespace>/<source_uri>`,
  which `cat` reads back. A path may hold `:`: split a line at the first `:<digits>:`.
- On a terminal, a character that is not printable is shown escaped; piped output is the
  text as stored.
- Exit codes are grep's: 0 when something was printed, 1 when nothing was (an empty
  folder, a range past the end, no match), 2 when the command could not run: a refusal of
  the server, a document that does not exist or that you cannot read, or a field or an
  operation the server does not support.

## Code anchors

A document says which code it describes with anchors. Each write records the document's
sections and its anchors, resolved on the code index, and answers what it could not
read or find in `anchor_warnings`. An anchor never refuses a write: the document is
stored whatever its anchors say.

An anchor is written in one of these forms:

| Form        | Example                                   | Names                                                           |
| ----------- | ----------------------------------------- | --------------------------------------------------------------- |
| `#Name`     | `#charge_card`, `#Invoice.total`          | a definition of that name in any file of the repository         |
| `path#Name` | `src/billing.py#charge_card`              | a definition of that name in that file; `Name()` reads the same |
| `path`      | `src/billing.py`                          | a file                                                          |
| glob        | `src/billing/**`, `**/*.test.ts`, `docs/` | the files it matches, as `code.search` reads a glob             |

A leading `./` or `/` and surrounding quotes are removed; a trailing `/` reads as
everything below the directory. A negation (`!`), a backslash, a `..` segment and a
control character are refused.

Anchors are declared in two places. The frontmatter declares anchors of the whole
document, under any of the keys other tools already write, as a YAML list or one
comma-separated string:

```markdown
---
paths: [src/billing.py]
globs: "src/billing/**"
loom-repo: acme/billing
---
```

An inline marker on a line of its own declares anchors of the section it sits in.
Entries are separated by blanks, and an entry with a blank is quoted:

```markdown
## Refunds

<!-- loom:covers src/billing/refund.py#refund "docs/refund policy.md" -->
```

A marker inside fenced code is text. Marker lines are not part of the text search
reads. A `<!-- loom:… -->` line other than `loom:covers` draws a `bad_syntax` warning,
except the markers Loom writes: into an instruction file, `<!-- loom:learned -->`, a
setup block's `<!-- loom:start … -->` and `<!-- loom:end -->`, and a memory's
`<!-- loom:<id>.<hash> -->`; into a pull request description, the start and end markers
of its Loom decisions block (`<!-- loom:decisions-start … -->`,
`<!-- loom:decisions-end`). A frontmatter is never read as a heading: the section of a
document's first heading starts after it.

| Frontmatter key                                           | Value             | Effect                                                                                |
| --------------------------------------------------------- | ----------------- | ------------------------------------------------------------------------------------- |
| `paths`, `globs`, `applyTo`, `fileMatchPattern`, `covers` | anchors           | Anchors of the whole document.                                                        |
| `loom-repo`                                               | a repository      | The repository the anchors name code in, when nothing before it in the order applies. |
| `loom-auto-anchors`                                       | `true` or `false` | `false` turns off the document's [automatic anchors](#automatic-anchors).             |
| `loom-check`                                              | `true` or `false` | Recorded with the document.                                                           |
| `replaces`, `supersedes`                                  | addresses         | Recorded as the document's links.                                                     |
| any other key                                             | a single value    | A [property](#frontmatter-properties) of the document.                                |

A frontmatter over 8,192 bytes, or one the YAML loader refuses (a YAML alias or
anchor, an explicit tag, a merge key, a key written twice, deep nesting), declares
nothing and draws one `bad_syntax` warning.

### The repository an anchor names code in

The first of these that applies gives the document's repositories:

1. The repository whose trunk code namespace the document's namespace is.
2. Its `repo:<id>` tags, all of them.
3. Its `loom-repo:` value: a repository id, a git remote URL, `host/owner/name`,
   `owner/name` or a code namespace.
4. Its namespace's default repository, which a namespace administrator sets with
   `namespace.register` `document_repo` (a repository they read; `''` clears it).
   `namespace.get` serves it in `document_rules`.

A document source's `repo` setting (`knowledge.source.add` and `update`, shared sources
only) tags each of its documents `repo:<id>`; a changed setting retags the live documents
over the next governance passes, their text untouched. A mirrored source takes no `repo`
tag.

A document scoped to more than eight repositories keeps the first eight. Anchors are
resolved on the code index of the scope's repositories the writer reads, and taken at
the commit the repository was last fetched at. Before a repository's first index its
anchors wait unresolved (`not_indexed`); the document's next write after that index
resolves them, even one that sends the same text. An anchor that more than one of those
repositories holds tracks nothing (`ambiguous`). A repository the writer cannot read
answers as one Loom does not know: the anchor stays unresolved with reason
`repository_unknown`, and the warning reads the same for both, also when a reader of
the repository wrote the same text before.

### What a write answers

`knowledge.add`, `knowledge.upsert` and each `knowledge.bulk_add` entry answer
`anchor_warnings`, a list of `{code, declared, channel, section, detail, text}`, where
`text` says what is wrong in one sentence. `knowledge.add` and `knowledge.upsert` also
answer a `note` that counts the warnings and quotes the first one:

| `code`                 | When                                                                                                                                   |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `bad_syntax`           | An entry, a marker or the frontmatter Loom cannot read; `detail` says why.                                                             |
| `no_repository_scope`  | The document declares anchors and no repository applies.                                                                               |
| `repository_unknown`   | A `repo:` tag, the `loom-repo:` value or the namespace's default repository (`detail` `default`) names no repository the writer reads. |
| `glob_matches_nothing` | A file or glob matches no file at the commit `detail` names.                                                                           |
| `symbol_unresolved`    | A name has no definition (`not_found@<commit>`) or several (`ambiguous@<commit>`).                                                     |
| `limit_exceeded`       | A bound below was reached; `detail` names it.                                                                                          |

In a document of several repositories, `detail` is `repositories` for a file or glob
none of them holds, and `ambiguous_repositories` for an anchor more than one of them
holds: under `glob_matches_nothing` for a file or glob, under `symbol_unresolved` for a
name.

A document keeps at most 500 declared anchors and 8 globs without a literal directory
(such as `**/*.ts`); an entry holds at most 1,024 characters and a glob 200. A write
answers at most 100 warnings. `knowledge.list` counts each document's warnings in
`anchor_warnings`. A count above 0 comes with the row whether `fields` names it or not; a
row with no warnings carries the key only when `fields` is unset or names it.

When recording the sections and anchors fails, the write is still stored and answers no
warnings; its next write records them.

### Automatic anchors

In a document with a repository, each name a section writes as code (`` `refund` ``)
becomes an anchor of that section when it resolves to one definition, preferring the
files the section's or the document's file anchors name: the first 16 of a section's
first 64 names. A name the index does not have yet waits (`pending`) while the index
trails the fetched commit, a qualified name (`Invoice.total`) also while it does not, and
expires after `memory_code_links_pending_days` if it never resolves. A name that resolves
to nothing draws no warning. A section with more than 16 names that resolve draws
`limit_exceeded` with `detail` `automatic:16/<n>`, and a document keeps at most 4,000
anchor rows (`anchor_rows:4000`).

Automatic anchors are on only when every level allows them; explicit anchors hold at
every level:

| Level         | Turned off by                                                                                                |
| ------------- | ------------------------------------------------------------------------------------------------------------ |
| repository    | `code.repo.set_documents` `auto_anchors: false`                                                              |
| excluded path | a `code.repo.set_documents` `auto_anchor_exclude` glob matching the file's path, else the document's address |
| namespace     | `namespace.register` `document_auto_anchors: false`                                                          |
| document      | `knowledge.update_metadata` `auto_anchors: false`, kept through every later write and sync                   |
| frontmatter   | `loom-auto-anchors: false`                                                                                   |
| section       | a `<!-- loom:auto-anchors off -->` line in the section (above the first heading: the whole document)         |

The default exclusions are `CHANGELOG*`, `HISTORY*`, `RELEASE*`, `**/release-notes/**`,
`**/adr/**`, `**/adrs/**` and `**/decisions/**`. Turning a level off removes the automatic
anchors it covers and closes their open parts as `auto_anchors_off`: the repository and
namespace switches and the exclusions within a pass or two of the anchor worker, in the
name of whoever changed them; the document switch, the frontmatter key and a marker at
their write, in the writer's name. A file anchor then stops following the names its
section cites and marks only when its file moves or goes. A marker or an inline anchor
added to a section, or removed from it, takes effect at that write, though the section's
other text stands.

### Anchors in the outline

`knowledge.outline` answers, for each entry of `sections`, the section's `section_key`
(kept across a heading rename, a move and a level change), its `address` (its title,
or its heading path when another heading has the same title), `section_sha256` and its
`anchors`. `document_anchors` holds the anchors of the whole document and of sections
no entry lists, `anchor_warnings` the warnings of the last write, `scope_via` where the
repository scope comes from (`trunk`, `tag`, `frontmatter`, `default` or `none`), and
`repositories` the scope's repositories the caller reads. `anchors_current` is false
while the record is behind the document's text. `automatic` says whether automatic
anchors are on (`allowed`), the first level that turned them off (`off_by`, with the
glob in `excluded_by`) and the sections a marker turns off (`off_sections`, `''` for a
marker above the first heading, which turns off the whole document); it is served only
to a caller who reads every repository of the scope.

Each anchor carries its `declared` text, `channel`, `kind`, `section` and `state`:
`fresh` (found at `anchored_commit`), `missing` (a file or glob that matches nothing,
or a followed symbol whose definition is gone) or `unresolved`, with `reason`
`not_found`, `ambiguous`, `not_indexed`, `no_repository_scope` or `repository_unknown`.
`tracks` is true for a symbol, and for a file whose section cites names it defines;
`coverage_only` says why another anchor only records what the section covers (`glob`,
`file_no_names`, or `auto_off` when automatic anchors are off in its section as the
caller sees them). The repository, path, name, lines and commits go only to a caller
who reads the repository (`code_details`); anyone else is served them empty. A caller
who does not read every repository of the scope is served a file, glob or name warning
with an empty `detail` and its `text` without the commit. Automatic anchors, and the row
a frontmatter file anchor gets in each section that cites names its file defines, go only
to a reader of their repository; the `automatic:` and `anchor_rows:` bounds go only to a
caller who reads every repository of the scope, in the outline and in a `knowledge.list`
count alike.

## Facets

A source profile's facet rules ([facets](../architecture/links.md#facets)) give each item
of the source typed field values, such as a component, a severity or the time it was
opened. `knowledge.search` and `search.query` filter by them and count their values.

**Filters.** `facets` maps a field to a condition: a value, a list of values (any one
matches) or a range `{"gte": ..., "lte": ...}` with inclusive bounds, either one alone.
Every field it names must match. It takes at most 16 fields, and a list at most 100
values. The sources in scope are the active sources of the namespaces searched, or those
its `sources` and `kinds` select when it sends them. A value is parsed under each type
the sources declare for the field and compared in its stored form, so a request need not
know how a value was written at its source. An enum value matches without regard to
case, in each spelling a source in scope lists it in, and a value no source lists
refuses. A range reads a number, a duration in seconds,
a datetime in ISO 8601 or a version in dotted digits. The filter is a term of every
leg's statement and of the pass over [mirrored copies](#who-reads-a-sources-copies), so
a filtered page fills from the items that match.

**Counts.** `facet_counts` names the fields to count, at most
`LOOM_KNOWLEDGE_FACET_COUNT_MAX_FIELDS` (8). The answer's `facet_counts` holds, for each
field, its `values` with their `count`s, the most frequent first and ties by value, at
most `LOOM_KNOWLEDGE_FACET_COUNT_MAX_VALUES` (50) or the request's `facet_values` when
it asks fewer. It also holds `other_count`, the value counts not listed (an item with
two unlisted values adds two), `distinct_values`, and `missing`, the items with no value
for the field. The counts cover the count set: every readable item that passes the
request's filters and exact-text predicates (`contains`, `match: "all"`), whatever the
ranking, not only the page returned. An item is counted once, however many of its
passages pass, and a mirrored item once, however many places hold its copy. The answer's
`coverage.facet_counts_scope` is `filters` when it holds counts. The counts include the
archived items `lifecycle: "exclude_archived"` leaves out of the hits, since archiving
is judged as the hits are served. An item not yet embedded under the deployment's
embedding model is not counted, as a search does not find it. A field whose
[class](../architecture/sharing.md#field-classes) your access does not include, in the
namespace that stores an item, counts that item's values under the one value `masked`.

A mirrored copy is counted only for a reader whose access plan admits its access list,
as a search admits its passages. A count checks at most
`LOOM_KNOWLEDGE_FACET_COUNT_ACCESS_LISTS_MAX` (1,000) distinct access lists, the largest
first. The items of the lists past it are left out, and `coverage` names leg
`facet_counts` `partial` with reason `access_lists`. A check whose source states could
not be read leaves the copies out with reason `sources_unread`, and the hits' copies
with them. An answer whose mirrored hits lose their access proof serves its other hits,
and counts that held mirrored copies are withdrawn with leg `facet_counts` `unavailable`
and reason `sources_unread`. Counts that cannot be read answer leg `facet_counts`
`unavailable` with the error's code, and the hits are served as without `facet_counts`.
Under `search.query`, counts still running as the call's latency budget runs out are
stopped with leg `facet_counts` `cut_off` (`deadline`), and the hits are served; access
lists not yet checked as it nears are left out with leg `facet_counts` `partial`
(`deadline`). Under
the Postgres authority the counts read the copies ClickHouse holds and check one copy of
each access list against its committed head, so a copy deleted or given another list at
its head can count until the change reaches ClickHouse; it is always a copy in a
namespace the reader may search.

**Refusals.** Each is refused before the search runs. A 422 `VALIDATION_FAILED` carries
its `reason`: `unknown_facet` for a field no active source in scope declares, with
`declared` (at most 50 names) and `declared_more`; `facet_value_invalid` for a value no
declared type parses or an enum value no source in scope lists; `facet_range_type` for a
range over a field of another type; `facet_type_conflict` for a range over a field the
sources declare as two types (narrowing `sources`, `kinds` or `namespaces` to sources that
declare it with one type clears it); `limit_exceeded` for more counted fields than the
setting, naming it; and `facet_past_time` for either field beside `known_as_of` or
`as_of`. A condition on a field whose [class](../architecture/sharing.md#field-classes)
your access does not include, in a namespace whose items the search keeps (with `sources`
or `kinds`, one a selected source is registered in), is a 403 `AUTH_INSUFFICIENT` with
reason `field_class_not_granted` and `field`, as the items it keeps would confirm a value;
counting the field is served. A `live_sources` search refuses `facets`, which a live
source cannot apply. A search whose `sources` or `kinds` select no source reads no
declared field, so it refuses none of the first four and counts each asked field empty.
`search.query` refuses them as `knowledge.search` does, before any section runs.

**On hits.** A search whose `fields` names `facets` (`knowledge.search`, or
`search.query` for its knowledge hits) serves each document hit's facet values, by field,
each field's values sorted, as `knowledge.get` serves them: a mirrored hit's from its
copy, and `{}` for an item with none. Without it, hits carry no `facets` key. Over MCP
the values are fenced as data, as is the text of an item copied from outside Loom, and so
are the values of `facet_counts`.

**Document sets.** An `insights.query` [document set](../reference/sql-surface.md#document-sets)
takes `facets` as a search does, checked against the declared fields of the namespace's
sources, or those the set's `sources` and `kinds` select, before any document is read. It
holds the items a search ordered by date with the same filters lists, the items the same
filters count.

**People.** A count over a field the sources declare as `person` is refused with
`person_grouping_denied` where a namespace the search reads turned
[person grouping](namespaces-and-sharing.md#person-grouping) off, naming the refused
`fields` and the namespaces (`denied_in`), and each of those namespaces gets an audit
row, whether or not the field's class is hidden from you. A filter on one person still
works there: `facets: {"assignee": "<address>"}` keeps that person's items, and the other
fields are counted. A filter that compares the values of a field whose class is hidden
from you is refused 403 `field_class_not_granted` before the person-grouping check and
writes no audit row.

`knowledge.source.list` answers `facet_fields`, each field the namespace's active
sources declare with its declared `types` and `masked: true` when its class is one your
access does not include (null when they could not be read), and
`facet_count_fields_max`, the most fields one search counts. The dashboard's **Find a
passage** panel lists them beside its filters: each counted field's values with their
counts, a value that filters by itself, "Other" and "No value" counts, and a control by
type for a field it does not count. A `masked` field's counts are shown as text, with no
filter control, and a filter on it that the address carries is left out of the search and
listed to remove.

```bash
loom call knowledge.search query="checkout outage" \
  facets:='{"severity": ["high", "critical"], "opened": {"gte": "2026-03-01T00:00:00Z"}}' \
  facet_counts:='["component", "severity"]'
```

### Facet aggregates

`knowledge.query` reads a facets dataset, `{"kind": "facets", "fields": [...]}`, as a
table: one row per live readable item of the namespace, and a column per named field
(at most 32) holding the item's values of that field. `sources` and `kinds` (at most 32
each) narrow the rows to the items of those live sources, both holding; unset, every
source is read. A name that is no live source of the namespace, of one of `kinds` when
it names any, is refused with `unknown_source`. The items are the count set a search
counts facets over ([counts](#facets)), so a mirrored copy is read for a reader whose
access plan admits its access list and counts once under its home's item.

A facets dataset is read alone, with `group_by` and `aggregates`: no join, no second
dataset and no `select`. Each field is read under the one type the selected sources
declare for it, by its column, its filters and its coverage alike.

| Aggregate           | Fields                     | Answers                                                                                |
| ------------------- | -------------------------- | -------------------------------------------------------------------------------------- |
| `count`             | none, or any               | the items, or with a column the items holding a value of the field                     |
| `count_distinct`    | any                        | the distinct values                                                                    |
| `sum`               | number, duration           | the sum, or null over no value                                                         |
| `avg`, `min`, `max` | number, duration, datetime | the value, or null over no value                                                       |
| `p50`, `p95`        | number, duration, datetime | the exact quantile, interpolated between the two nearest values, or null over no value |

A field whose [class](../architecture/sharing.md#field-classes) your access does not
include in the namespace is a hidden column: a group by it answers the one group
`masked`, its `count` the items holding a value, and every other aggregate of it null.

An aggregate reads every value of the items in its group, so an item with two values of
a measured field adds both. A datetime aggregate answers a UTC instant, measured to the
millisecond. `p50` and `p95` apply only to a facets dataset.

A group reads a field's values: an item with two values of the field counts once under
each, and an item with none under no group. A datetime field groups by its instant, or by
`day`, `month` or `year` (in UTC) with `bucket`, which answers a date.

`where` keeps the items that match every condition: `eq` and `in` compare a value as
[facet filters](#facets) do, `lt`, `le`, `gt` and `ge` read a number, duration, datetime
or version as a range does, and `is_null` and `not_null` keep the items without or with a
value of the field, a hidden column's too. `order_by` names a result column; rows that
tie come back in group order. `limit` caps the rows, and `truncated` says more groups
matched.

The `receipt` holds the plan, the statement and its parameters, `items`, the items read,
and `coverage`, the share of them holding each named field, from 0 to 1. Its `snapshots`
is empty. `complete` is false when the count set left readable items out, and `incomplete`
says why: more access lists than `LOOM_KNOWLEDGE_FACET_COUNT_ACCESS_LISTS_MAX` to check,
source states that could not be read, or a call that came near its deadline before every
access list was checked. A plan that needs more rows, time or memory than one request may
use fails with `422`, never part of an aggregate.

**Refusals.** Each is refused before the read. A 422 `VALIDATION_FAILED` carries its
`reason`: `facet_dataset_alone` for a facets dataset beside another dataset, a join or
`select`; `unknown_source`, with `index` and `nearest` as for a search's `sources`;
`unknown_facet` for a field no selected source declares, with `declared` and
`declared_more`; `facet_type_conflict` for a field the selected sources declare as two
types, with `types` (`sources` names the ones that agree); `facet_filter_op` for a filter
other than those above; `aggregate_type` for an aggregate over a field of a type it does
not take, with `field` and `fn`; `facet_value_invalid` and `facet_range_type` as for a
search's facet filter; and `person_grouping_denied` for a `group_by` over a person field
where the namespace turned [person grouping](namespaces-and-sharing.md#person-grouping)
off, a hidden column too. A `where` on one person and an aggregate over the field are no
grouping and are served there, unless the `where` compares a hidden column's values; an
aggregate of a hidden column answers as above. An `eq`, `in`, `lt`, `le`, `gt` or `ge` on
a hidden column is a 403 `AUTH_INSUFFICIENT` with reason `field_class_not_granted` and
`field`, as for a search's facet filter. That 403 comes before the person-grouping check
and writes no person-grouping audit row.

```bash
loom call knowledge.query \
  datasets:='[{"kind": "facets", "fields": ["severity", "time_to_resolve"]}]' \
  where:='[{"column": {"column": "severity"}, "op": "in", "values": ["high", "critical"]}]' \
  group_by:='[{"column": {"column": "severity"}}]' \
  aggregates:='[{"fn": "count", "name": "items"}, {"fn": "p95", "column": {"column": "time_to_resolve"}, "name": "p95"}]'
```

## Frontmatter properties

Every top-level key of a document's frontmatter that the
[code anchors](#code-anchors) table does not name is a property: a status, an owner, a
date, served as text by key.

```markdown
---
status: accepted
owner: payments
decided: 2026-03-02
---
```

`knowledge.get` answers `properties`, here
`{"status": "accepted", "owner": "payments", "decided": "2026-03-02"}`, and each
`knowledge.list` row answers the same field whatever `fields` names. A string is served
as written, `true` and `false` as those words, a number in decimal digits without an
exponent (`1.5e+3` as `1500`) and a date, or a date and time, in ISO 8601. The
frontmatter is read as YAML 1.1, so an unquoted `12:30` is the number 750, `01234` the
octal number 668 and `no` the value `false`: quote a value to keep its text. A document
holds at most `LOOM_KNOWLEDGE_FRONTMATTER_PROPERTIES_MAX` properties (32 by default),
each key at most 64 characters and each value at most 256. A list, a mapping, a null
and a key or value past a bound is not served: `knowledge.add`, `knowledge.upsert` and
each written `knowledge.bulk_add` entry name it in `properties_skipped`, as `key: why`,
and store the document as written.

`property_equals` on `knowledge.list` keeps the documents whose properties equal every
pair it names, at most 4, each value not empty and compared exactly as text. A document
without the key never matches. The filter reads the recorded properties, never
a document's text, so it costs the same for long documents as for short ones; it filters
a [mirrored source's](#who-reads-a-sources-copies) copies too, and a page fills from the
documents that match. It does not combine with `delimiter`, which lists a whole folder.

```bash
loom call knowledge.list namespace=decisions property_equals:='{"status": "accepted", "owner": "payments"}'
```

A list row serves `properties: null`, and the filter does not match the document, while
the document's text has no record: a document written by an older server, until it is
written again, or one whose record failed to write, until its next write. Changing a
document's tags or other metadata keeps its properties and its place in the filter.
`knowledge.get` reads the properties from the text it returns, a deleted document's
included. A deleted document's list row and a copy of a source answer `null`, and so does
a read at a past time answered with passages (`as_recorded: identified`), which returns
no text. A frontmatter line `knowledge.get` leaves out declares no property it serves:
a passage the original [hid](#hidden-text) in it, or, under
`machine_authored: "exclude"`, a document a bot or an agent wrote, or a turn one wrote
that holds it ([text machines wrote](provenance.md#ranking-text-machines-wrote)). The
record a list row and `property_equals` read is parsed with every passage a default read
leaves out blanked, so the list and `knowledge.get` serve the same properties unless a
person shows such a passage to agents, or the read leaves out machine-written text. A
record an earlier build parsed holds a property a hidden line declares until the
document's record is parsed again
([hidden text](../architecture/living-documents.md#hidden-text)).

## Checking a quote

`knowledge.citations.check` takes up to 50 citations, each a reference to a document and
the words quoted from it, and answers for each one whether those words are in the
revision it cites. It calls no model and no embedder, stores nothing and returns no
document text. It is called by name: over HTTP, through the SDKs and `loom call`, and
over MCP through `loom_op`. In the dashboard, a document's preview on the Documents page has
**Check a quote**, which sends one quote for the document shown and shows the sentence
of the extracted text a found quote stands in. Citations of code go to
`code.verify_citations`.

A reference is built from a knowledge hit's own fields: `key` is the hit's `source_uri`,
`version` its `revision` and `namespace` its `namespace`. From a search hit to a check,
and to a second check that needs no quote (Python SDK, stock stack):

```python
from loom import Agent

async with Agent("dev", "local", "docs-bot", base_url="http://localhost:7777") as agent:
    found = await agent.client.knowledge.search({"query": "what does the retention sweep keep"})
    hit = found["results"][0]
    ref = {"namespace": hit["namespace"], "key": hit["source_uri"], "version": hit["revision"]}
    out = await agent.client.knowledge.citations_check(
        {"citations": [{"ref": ref, "quote": "keeps every pinned row"}]}
    )
    answer = out["citations"][0]
    # {"verdict": "found", "reason": "", "recheck": "29:22:6707…", "text_sha256": "c052…"}

    # Later: the token and the text hash stand in for the quote and the revision.
    kept = {"namespace": ref["namespace"], "key": ref["key"], "sha256": answer["text_sha256"]}
    again = await agent.client.knowledge.citations_check(
        {"citations": [{"ref": kept, "recheck": answer["recheck"]}]}
    )
```

The same check from a terminal:

```bash
loom call knowledge.citations.check --namespace local \
  citations:='[{"ref": {"key": "runbooks/retention.md", "version": 3}, "quote": "keeps every pinned row"}]'
```

Each citation is answered at its own position:

| `verdict`               | Meaning                                                                            |
| ----------------------- | ---------------------------------------------------------------------------------- |
| `found`                 | The words are in the cited text. The answer carries `recheck` and `text_sha256`.   |
| `not_in_cited_revision` | The cited text was compared and does not hold the words.                           |
| `unchecked`             | No comparison was made; `reason` says why ([below](#why-a-citation-is-unchecked)). |

A `not_in_cited_revision` answer carries the reason `partial_word` when the quote's
characters are in the cited text and every place they stand starts or ends inside a
longer word: the quote was cut inside a word, and the same quote in whole words may be
found. Its reason is empty when the characters are not there at all.

`verdict_counts` holds the three verdicts as keys, a verdict that no citation got at 0,
and sums to the number of citations. `reason_counts` counts each reason that occurred.
`note` repeats in words what the verdicts do and do not mean.

**The match is exact, on whole words.** Both the quote and the document go through one
compared form, and the quote must then stand in the document, starting and ending on
whole words.

- **What is folded.** Each run of whitespace becomes one space, so line breaks and
  indentation do not matter. Unicode compatibility forms are folded (NFKC): a ligature
  reads as its letters, a full-width or half-width form as the plain character, a
  no-break space as a space. Superscripts and subscripts are the exception and stay as
  written, because folding one changes a number: `10⁶ rows` is not `106 rows`.
- **Whole words at the quote's edges.** Where a quote starts or ends on a letter, a digit
  or an underscore, the character beside it in the document is none of those: "active
  namespaces" is not found in "inactive namespaces", and "supported in" is not found in
  "unsupported in". An edge on punctuation or a symbol needs no word edge. In text of a
  script written without spaces between words (Han ideographs, hiragana, katakana, Thai,
  Lao, Khmer, Myanmar) every character is a word by itself, so a quote may start and end
  anywhere in it. Hangul is matched on whole words, as Korean is written with spaces: a
  noun quoted without the particle joined to it is not found.
- **Everything else matters.** A quote whose case, quote marks or dashes were changed,
  whose Markdown markup was dropped, or whose middle was replaced by an ellipsis reads
  `not_in_cited_revision`.

Copy the quote from the hit's `content`, in whole words. A chunk of a long passage is a
window of the embedder's tokens whose edges step to a space nearby, but where no space
stands within reach its first or last word can be a piece of a word: a quote that takes
in that piece is not found, with the reason `partial_word`, and the same quote without it
is. The comparison is made on the whole document, so a quote that crosses two chunks is
found. A quote must be at least 12 characters in its compared form and at most 2,000 as
sent.

**Measured misses.** The table counts spans of whole words, 12 to 200 characters long,
sampled from the chunks of made-up files of every format an ingest reads and each looked
up in the document its chunk was cut from, and how many of them the check did not find:

| Format     | Spans sampled | Spans missed |
| ---------- | ------------- | ------------ |
| `markdown` | 96            | 0            |
| `html`     | 132           | 0            |
| `text`     | 804           | 0            |
| `sql`      | 432           | 0            |
| `toml`     | 312           | 0            |
| `csv`      | 1,212         | 0            |
| `pdf`      | 372           | 0            |
| `docx`     | 564           | 0            |
| `pptx`     | 420           | 0            |
| `xlsx`     | 732           | 0            |
| `parquet`  | 696           | 0            |

A Markdown, HTML, text, SQL, TOML or CSV file is counted on both write paths, as text
sent to `knowledge.add` and as an ingested file; a PDF, DOCX, PPTX, XLSX or Parquet file
is counted as an ingested file. From a checkout,
`pytest tests/unit/test_citation_check_fixtures.py -q` asserts these counts, and with
`-s` it prints them by format and write path.

**What a verdict does.** The op stores nothing and changes nothing, and a record that
acts on a verdict says so where it is described: the curator's
[draft step](../architecture/curator.md#the-draft-step) writes a drafted answer only
when each quote it rests on reads `found`, and its
[correction step](../architecture/curator.md#prepared-corrections) submits a plan only
when each quote of the plan does.

**`found` is not support.** It says the words are in the document. A runbook that reads
"Never run the sweep while a backup is in progress" answers `found` for the quote "run
the sweep while a backup is in progress", whatever claim the quote was attached to.
Whether a passage supports a claim is for the reader of both to judge; the verdict tells
them which cited sources still hold the quoted words.

**What a reference names.** With `sha256` set, the reference names the text with that
hash, and the revision number is not consulted. Without it, the reference names the
revision in `version`. A reference with neither is not checked: a revision is never
filled in from the live document. Only the live document is read, so a revision that is
no longer live is not compared.

| Since the reference was taken                                                   | Revision only                                | With `text_sha256` |
| ------------------------------------------------------------------------------- | -------------------------------------------- | ------------------ |
| The text was edited                                                             | `superseded`                                 | `superseded`       |
| `loom rechunk`, `update_metadata` with `reindex=true`, the same text sent again | `superseded`                                 | compared           |
| Title, description or tags edited                                               | compared; `superseded` if the edit reindexed | compared           |
| Deleted                                                                         | `missing`                                    | `missing`          |
| Deleted, then restored                                                          | compared                                     | compared           |
| Deleted, then added again with the same text                                    | `superseded`                                 | compared           |

A rechunk and a reindex give every document they touch a new revision without changing
its text, so they supersede every reference that carries a revision only. Keep
`text_sha256` of a `found` answer and send it as `ref.sha256`: such a reference still
reads `found` afterwards. `text_sha256` covers the document's text alone, in its
compared form; it is not the `content_sha256` the document row stores, which covers the
title too. `recheck` is a value to send back, not a place in any text an op serves: to
show a reviewer the passage, use the hit's `content` and, for an ingested file, its
`locator`.

### Why a citation is unchecked

| `reason`                | What Loom knows                                                                                                                                                                                          | Next step                                                                                                                                                   |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `superseded`            | The live text is not known to be the cited text. With a hash, the text changed. With a revision only, the revision moved, which a rechunk or a reindex also does.                                        | Read the document again and cite the live revision. To survive a rechunk, keep `text_sha256` of a `found` answer.                                           |
| `missing`               | Loom stores no live document at that address in the namespace: it was never written, was deleted or erased, or it is a document of a [connected source](#document-sources), which Loom does not compare. | Check the key and the namespace. A connected source's document stays unchecked.                                                                             |
| `unreadable`            | The caller has no viewer access to the namespace the reference names.                                                                                                                                    | Ask for access, or have a reader with access run the check.                                                                                                 |
| `revision_not_recorded` | The reference carries revision 0 and no hash.                                                                                                                                                            | Take the reference from a hit that carries a revision. A live document whose own revision is 0 gets a number when it is written again (`knowledge.upsert`). |
| `quote_too_short`       | The quote is under 12 characters in its compared form; a match would say nothing.                                                                                                                        | Quote a longer passage.                                                                                                                                     |
| `too_large`             | The document's stored text is over 512 KiB, and the check does not read it.                                                                                                                              | None in this op. Show the citation as unchecked.                                                                                                            |
| `over_budget`           | The request already read 2 MiB of text, named 4 namespaces, or filled one namespace's list of keys, which holds 100,000 bytes.                                                                           | Send this citation again in another call. A key that does not fit the list by itself stays unchecked.                                                       |
| `kind_not_checked`      | The reference's `kind` is not `document`.                                                                                                                                                                | None. The citation is counted, so the counts cover every citation sent.                                                                                     |

A request is refused whole only for its own shape or its own namespace: a citation that
carries both `quote` and `recheck`, or neither, is a 422, and a request namespace the
caller cannot read is a 403. A reference may name another namespace than the request's
(`ref.namespace`; `@me` is the caller's personal namespace). Each namespace a request
names is checked as a viewer read by the caller, and a citation into one the caller
cannot read answers `unreadable` with no token and no text hash, whether the document
exists or not. A check leaves one `namespace.restricted_access` audit row for each
[restricted](../architecture/security.md#restricted-namespaces) namespace it reads: the
row of the request's own namespace is the one every request to it leaves, and the check
writes the row of any other namespace its references name.

### Running the check

There is nothing to turn on and no setting. The op is
[experimental](../reference/status.md): no MCP toolset lists it, and `loom_op` calls it
by name. One call reads at most 2 MiB of document text, from at most 4 namespaces, and
skips any document whose stored text is over 512 KiB; a citation past a bound answers
`unchecked` with `too_large` or `over_budget`.

The op has a [rate-limit class](../reference/http-api.md#rate-limits) of its own,
`knowledge.citations.check`: a burst of 10 calls and one call a second for a namespace.
The bucket is the request's namespace's, whatever its references name. The class is
sized by the time a call at its bounds holds the server's interpreter, so send the
citations of one answer in one call, up to 50, not one call a citation.

Both reads of a call see the caller's own acknowledged write, as `knowledge.get` does: a
document written a moment ago is checked at the revision that write returned. For each
namespace it reads, a call runs two statements under the ClickHouse authority, an
identifier read and a text read, and four under the
[Postgres authority](../architecture/storage-authority.md), where each read also reads
the namespace's document heads. The text read is the one `knowledge.get` uses: under the
Postgres authority, when it meets a head whose document row ClickHouse does not hold, it
confirms that with one more read and leaves the document out of its answer, as it does
for every caller; it writes nothing to Postgres. A call leaves only its ledger row and
the audit rows above. It leaves no
[read receipt](../architecture/read-receipts.md): its answer carries a verdict and no
part of the document.

Those bounds are on the text Loom compares. ClickHouse reads a cited document together
with the granule that holds its key, up to 64 documents, in each data part that covers
its key, as it does for `knowledge.get`. A call that cites 50 documents scattered over a
large namespace therefore reads many times the text it compares; a call that cites one
document, or neighbours, does not.

Each call's row in `loom.agent_events` carries `out_verdict_counts` and
`out_reason_counts` in `args`, as `name=count` pairs, and a digest of the citations in
place of the quotes. No quote and no document text is stored. The share of
`not_in_cited_revision` and of each reason shows whether the check is useful or noisy
in a deployment:

```sql
SELECT verdict, sum(toUInt64(n)) AS citations
FROM loom.agent_events
ARRAY JOIN
    mapKeys(extractKeyValuePairs(args['out_verdict_counts'], '=', ',')) AS verdict,
    mapValues(extractKeyValuePairs(args['out_verdict_counts'], '=', ',')) AS n
WHERE operation = 'knowledge.citations.check' AND ts > now() - INTERVAL 7 DAY
GROUP BY verdict
ORDER BY citations DESC
```

After `loom rechunk` or a reindex, a citation that was checked before and kept with its
text hash still reads `found`. One kept with a revision only reads `superseded`; check
it again from the live document.

### A proposal that keeps its citations

A proposal written with `citations`
([citing a document on a proposal](memory/writing.md#citing-a-document-on-a-proposal))
is checked once when it is written, and its row keeps a reference in place of each cited
document revision:

```json
{
  "kind": "document",
  "namespace": "handbook",
  "key": "policies/returns.md",
  "version": 3,
  "sha256": "<text_sha256 of the compared text>",
  "doc_sha256": "<content_sha256 of the document row>",
  "recheck": ["<the token of each quote that was found>"],
  "missed": 1
}
```

`namespace` is the resolved name, never `@me`. `sha256` and `doc_sha256` are empty when
no quote of the revision was found, and `missed` counts the quotes that were not. The
reference holds no quoted text and no count of verdicts. `memory.proposals` and an
acceptance through `memory.proposal_decide` send the kept tokens through this check
again, as `recheck` with `ref.sha256`, under the token of the caller who reads the
proposal: every count a reader is served is a fresh check for that reader, held to the
bounds above.

A correction's change plan keeps its citations the same way: when the plan is submitted
each quote is checked under the author's token, and the plan stores a reference to each
cited revision with the tokens of the quotes that were found, never the quoted text. A
citation that cannot be checked refuses the plan. Each reader of the plan gets the
verdicts their own token computes, and for a found quote the passage around it
([corrections](../architecture/corrections.md#change-plans)).

## Inspecting a namespace's documents

`knowledge.inspect` (viewer) reports what a namespace's documents are, which of their
versions ClickHouse reads as live, what was extracted from them, and where their
`knowledge.ingest` jobs stand. It reads what is stored, parses only the texts
`check_texts` sends (a branch's Markdown files, checked against the trunk and answered in
`check_results` alone; see [the document
check](./living-documents.md#a-branchs-markdown-files-check_texts)), never calls an
extractor and writes nothing. It is in the [assistant
toolset](../reference/mcp.md#the-assistant-toolset), and the dashboard's assistant panel
shows it as the card of its "What documents does it hold?" starter. `sample_limit` (0–100,
default 20) bounds the listed documents and every finding's samples.

- **`documents`**: live and deleted (`knowledge.delete`) documents by format (the row's
  `format`, which `knowledge.ingest` sets, else the `ingested_format` a source sync
  records in its metadata (`transcript`, `markdown`, `slides`, or the extractor's `pdf`,
  `pptx` or `docx`), else the stored content type, else the extension of the original
  filename or the `source_uri` path) and by `source_uri` scheme, and the newest ingest. A
  document row holds only its current version, and its `revision` numbers it (1, 2,
  ...): `earlier_revisions` sums the revisions before each current one, and `unnumbered`
  counts rows no write numbered (`revision` 0). An earlier revision's text is known only
  through its retired chunks. `retired_versions` counts those chunk versions: the ones a
  later write or a delete replaced, and every `knowledge.ingest` attempt that inserted
  chunks and never published (failed, cancelled, or beaten by a later write), which no
  revision numbers.
- **`chunks`**: the live chunks per embedding model, how many carry a vector, and
  `searchable`, the ones under the server's model (`embedder_model`) with a vector:
  `knowledge.search` reads no others.
- **`postings`**: the state of the namespace's
  [lexical index](#searching) (`none`, `filling` or `complete`), `chunk_rows` (the
  chunk rows of its postings, one a chunk whose postings are stored, of the versions
  not retired), `rankable_chunks` (the live chunks with text and a vector under the
  server's model), `checked_at` with `filled_by_last_check` and
  `orphans_found_by_last_check` (what the worker's last check wrote, and the versions
  it found with postings and no chunk; null and zero before the first check, and while
  a sweep under way or a reset has replaced the record of the last one), and
  `reset_requested_at` while a requested reset waits for its delete. A namespace with
  no chunk reads `none` with zero counts. A lexical search ranks the namespace from its
  postings when the state is `complete` and `chunk_rows` is not below
  `rankable_chunks`, and from chunk text otherwise; the two counts are the ones the
  search compares. Above 100,000 rankable chunks, a namespace a search ranks from
  chunk text gets the finding `lexical_ranks_from_text` (`system_state`, `info`) in
  `findings`, its count the rankable chunks: each lexical search of the namespace
  reads the text of every one. Its `detail` says which holds: the state is not
  `complete`, or it is and the namespace holds fewer chunk rows than rankable chunks,
  with both counts. It is listed only when it matches. The block is read at each call,
  where a search keeps the state for 30 s and the two counts for as long as its corpus
  statistics (`LOOM_KNOWLEDGE_BM25_CORPUS_TTL_S`), so a search can follow the block by
  that long. The block is null, and the check skipped, when its read failed or the
  server has no embedding model.
- **`listed`**: the newest live documents, each with its version, its `revision`, the
  `ingestion_id` of the `knowledge.ingest` job that published it (empty for a text
  write), its retired versions, its live chunks (searchable, unembedded, under another
  model, distinct versions, characters per chunk) and its decisions. `listed_complete`
  says whether the list holds every live document (under the Postgres authority, also
  that every commit was published and the listed rows were checked). Under the Postgres
  authority the document sections read ClickHouse, which can trail what Postgres
  committed: `skipped` counts the commits whose publication has not finished, and a
  listed document is kept only while `knowledge.get` serves it at that version ([storage
  authority](../architecture/storage-authority.md#knowledge-documents)).
- **`decisions`**: the live decision rows whose `source_resource_id` cites a section of
  a document (`knowledge:<namespace>/<source_uri>#<section>`, as
  `loom decisions extract` writes it), per listed document and for the namespace. A
  citation of `doc#v2#Intro` counts for the document `doc#v2`, never for `doc`. Each
  stage is counted apart: `decided`, and `proposed` (a decision recorded with
  `stage="proposed"`, tagged `decision:proposed`). Within a stage, `total` splits into
  `confirmed` (a person attested the current content, a correction they confirmed
  included), `pinned` (pinned, with no person's confirmation; for a proposal a pin backs
  its wording, not a choice) and `unconfirmed` (the rest), so the three add up to
  `total`. `process_checked` counts the unconfirmed rows only a service account checked,
  and `source_changed` and `outcome_known` the rows tagged `source-changed` and those with
  a recorded outcome. Rows the extractor wrote into a repository's namespace are not
  counted. Its `definition` says this in plain words, and its `refs` lists the field,
  citation format, command, op and tag the definition means. The dashboard prints a
  stage as "Decided: 12 (4 confirmed, 2 pinned, 6 unconfirmed, 1 checked by a process,
  0 source changed, 1 with an outcome)".
- **`findings`**: one per check, in the shape of the [audit's
  findings](./namespaces-and-sharing.md#reading-a-namespaces-health), a clean check at
  `info` with count 0. `documents_without_chunks`, `unembedded_chunks` and
  `chunks_under_other_model` are `system_state`: the server's own state.
  `mixed_live_versions` is a `usage_heuristic`: live chunks of two versions of one
  document. Every write that stores a new version at a `source_uri` retires the earlier
  one, so the state means a write in flight, a write of a build one release behind, or
  an insert whose outcome was not confirmed: a `knowledge.ingest` publish passes through
  it briefly, or until the job's next run when it could not confirm its insert. Search
  serves one of the two versions: the newest among the passages it ranked (the one dated
  latest in a search [ordered by date](#ordering-by-date)) under the ClickHouse
  authority, and the current version under the Postgres authority (a document written
  before its namespace had heads excepted), where the finding counts an older one whose
  retirement is still owed. A search with `known_as_of` serves both under the ClickHouse
  authority. Each finding names the documents `knowledge.ingest` published apart
  (`ingested`, `ingested_samples`). A text document the three `system_state` findings
  count is repaired with `knowledge.update_metadata` and `reindex=true`, a writer's call
  that cuts and embeds the stored text again under the server's model;
  `loom rechunk --source-uri <uri>` does the same on the server host, where the
  deployment's operator runs it. A text document with two live versions is written again
  with `knowledge.add` or `knowledge.upsert`. An ingested document is repaired with
  `knowledge.ingest` of its original (`GET /v1/knowledge.download` serves it), since a
  text write re-cuts its rendered text and clears its format, parser, coverage and
  ingestion. For `mixed_live_versions` on an ingested document, a job of the source
  still processing at its publish stage settles the state on its next run, so it is
  re-ingested only when no ingest of the source is open. Each finding's text says this
  in plain words, and its `refs` lists the exact names it means. After them come the
  [document check](./living-documents.md#the-document-check)'s findings on anchors,
  links, built-from sources, near-duplicate sections and size budgets, each naming its
  documents and sections in `sections`; `finding` with `sample_cursor` pages every place
  of one of them, and `document_budget_bytes` and `section_budget_bytes` set the budgets
  for the call.
- **`ingestions`**: the namespace's `knowledge.ingest` jobs (their rows are kept 30
  days) by state, `stalled` for a processing job no worker has updated within its lease,
  when the oldest open job was queued, and the sources with a job and no live document (a
  first ingest, or one after a delete, queued or failed; not a source deleted after its
  last job ended), listed newest first in `without_document_listed`. `worker_enabled` and
  `extractor_configured` are this server's settings (`LOOM_KNOWLEDGE_INGEST_ENABLED`,
  `LOOM_DOCUMENT_EXTRACTOR_URL` or a document format's route in
  `LOOM_DOCUMENT_EXTRACTORS_JSON`, where a transcriber's `audio` or `video` route does not
  count); the jobs show what the deployment did. Under the Postgres authority these counts
  and the listed jobs read ClickHouse's copy of each job, with the cancels Postgres holds,
  and `skipped` counts the compared jobs whose latest state that copy does not hold; a job
  that ended before its last state reached that copy shows its earlier state until it
  expires ([storage authority](../architecture/storage-authority.md#ingestion-jobs)).
- **`extraction`**: the live documents an extraction published, how many are incomplete,
  and per capability the artifact's `coverage.lost` names (`sql_structure`, `exact_keys`,
  ...), the documents that lost it.
- Each listed document also carries its **`extraction`** (the coverage's `unit`,
  `total`, `extracted`, `failed` and `lost`; null for a text write) and its **`jobs`**:
  how many its `source_uri` has, the `latest`, and the `current` one, the oldest open job
  when one is (the one a worker runs next) else the latest. `open_ingestion_id` names
  that open job, so a caller that did not start the ingest can pass it to
  `knowledge.ingest_status` or `knowledge.ingest_cancel`. A job carries its state, stage,
  attempts, `error_code`, its `failure_class`, and when it was queued, last changed,
  ended and is next due; its error message is not returned. The job rows hold no start
  time. A pending job with a cancel requested reads `cancelled`, the state
  `knowledge.ingest_status` answers, though its row stays pending until a worker takes
  it; its other fields are the row's. `replaced` says no job is open and the source's
  document row was written or deleted after the newest ended: a text write and a delete
  write no job row, so that job no longer says what search serves. A metadata edit,
  with or without `reindex`, and a write of the text the document holds with no new
  original keep the row's `ingested_at` and replace nothing. A draft's publish stores
  the time of the publish, whatever its text, and counts as a text write.
- **`ingest_findings`**: one per check, in the same shape, each sample a `source_uri`
  with its job's id in `ingestion_ids`, and `without_document` counting the sources with
  no live document. A source is judged by its current job, and a `replaced` one by none
  (`ingestions.replaced` counts them):
  - `ingest_backlog` (`system_state`): a job pending or processing whose last attempt
    did not fail, that a store or embedder outage put back (`failure_class` `retrying`),
    or that a worker is running again after any outage. A young backlog is the queue
    working: the worker runs one job per pass.
  - `extractor_unavailable` (`system_state`): no extractor takes the format
    (`format_unavailable`), or the one routed to it is unreachable, slow past its timeout
    or failing, whether the job failed or waits to retry, or answered an artifact that
    breaks the [extractor contract](../reference/extractor-contract.md)
    (`invalid_artifact`).
  - `ingest_missing_access` (`system_state`): the stored original could not be read
    (`original_gone`), or the extractor refused the server's credential (401, 403 or
    407).
  - `ingest_content_rejected` (`contract_violation`): the extractor refused the file, or the
    server refused what it made of it (`incomplete_extraction` without `allow_partial`,
    `no_text` or `too_large`). `resource_limit`: the extractor passed its own memory or
    output limit, or its artifact was over `LOOM_DOCUMENT_EXTRACTOR_MAX_ARTIFACT_BYTES`. The
    earlier revision, if any, still serves.
  - `ingest_failed_on_server` (`system_state`): the job failed on the server's side,
    neither the file's nor the extractor's fault: a store or embedder outage that used up
    `knowledge_ingest_max_attempts`, runs cut off before they finished (both
    `retries_exhausted`), or a server defect (`internal`).
  - `extraction_incomplete` (`usage_heuristic`): a live document published with less
    than its whole source, a unit failed or a capability lost.

  A revision conflict (a later write of the source landed first, or `expected_revision`
  did not hold) has no finding: it counts in `ingestions.failed`, and the revision that
  landed is what search serves. Each remedy says in plain words what clears it, and
  `refs` lists the exact names it means.
  Coverage counts pages only when an extractor reports `pages` as its unit; no field
  records an OCR fallback.

- **`memory_findings`**: `namespace.audit`'s `oversized_values` and `episodic_blobs`,
  memory rows that may belong in documents, cited by code and count. `mentor.brief`
  reports the same shape for one agent as `documents_as_memories`.
- **`skipped`**: each section that could not be read or was read in part, as
  `section: reason`; an unread section's fields are null or empty, not zero. Under the
  Postgres authority it also says what a section that was read may miss (storage authority:
  [documents](../architecture/storage-authority.md#knowledge-documents),
  [jobs](../architecture/storage-authority.md#ingestion-jobs)).

Documents and their jobs are the namespace's under any read scope, as every `knowledge.*`
read serves them (`knowledge.ingest_status` answers any job of the namespace by id).
Under a token narrowed to one user or session, the decisions count only the rows inside
that scope, and `memory_findings` is skipped, since the audit reads every user's rows.

## Replacing, editing and deleting

| You want to                                                 | Use                                                                                       | What happens                                                                                                                                                          |
| ----------------------------------------------------------- | ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Replace a changed document                                  | `knowledge.upsert` (same `source_uri`)                                                    | New chunks are written; the previous version's chunks are marked superseded and kept for history.                                                                     |
| Replace a document only if its revision is the one you read | `knowledge.upsert` with `expected_revision`                                               | Stored only over the revision you read; otherwise `outcome: conflict` and nothing is stored ([below](#concurrent-edits)).                                             |
| Record the documents a page was built from                  | `knowledge.upsert` with `derived_from`                                                    | The page is marked when one of them changes or is deleted ([built from](./living-documents.md#built-from)).                                                           |
| Supersede other documents                                   | `knowledge.upsert` with `replaces`                                                        | Their marks close, and reads name this one in `replaced_by` ([replaces](./living-documents.md#replaces-and-renames)).                                                 |
| Load a corpus again                                         | `knowledge.bulk_add` with `replace=true`                                                  | Each changed entry replaces its document; an unchanged one is skipped ([below](#reloading-a-corpus)).                                                                 |
| Change the title, tags or blurb                             | `knowledge.update_metadata`                                                               | The document row changes; chunks keep the old context in both legs unless `reindex=true` rewrites it.                                                                 |
| Rename a document                                           | `knowledge.upsert` at the new URI with `replaces`, then `knowledge.delete` of the old one | `source_uri` is the identity agents cite, so it is not editable; a get of the old address names the new one ([renames](./living-documents.md#replaces-and-renames)).  |
| Remove a document                                           | `knowledge.delete`                                                                        | Chunks and the document row are superseded; searches stop returning them at once. Decisions mined from it alone are retired ([below](#restoring-a-deleted-document)). |
| Bring a deleted document back                               | `knowledge.restore`                                                                       | The deleted version and its chunks are live again ([below](#restoring-a-deleted-document)).                                                                           |
| Move documents to another collection                        | `knowledge.move`                                                                          | Each is written in the new place whole and deleted where it was ([below](#moving-documents)).                                                                         |
| Erase a person's or a namespace's data                      | [`erasure.request`](./memory/retention-and-erasure.md)                                    | The erasure saga deletes documents, chunks and stored originals, and cascades to external systems.                                                                    |

`knowledge.add` at a `source_uri` that holds a document replaces it for search under
both storage authorities, as `knowledge.upsert` and each `knowledge.bulk_add` entry do:
the earlier version's chunks are marked superseded and kept for history. While a
document is being replaced, a search returns passages of one version of its
`source_uri`: the older one until the new passages rank, the newer one after, never
both. A lexical search whose ranking ran before the new version's postings were stored
and whose row read ran after the earlier version was retired returns no passage of that
document. Once the write is answered, a search returns the new version
([limits](#limits)). `knowledge.upsert` also reports duplicates without
blocking: `duplicate_of_uri` names a live document under another URI with the same
title and content hash, and `duplicate_chunk_count` counts new chunks whose hash
already lives under another URI. The caller decides whether to keep both.
`knowledge.dedup_list` lists such clusters for a namespace, and `knowledge.dedup_resolve`
supersedes one side (`keep_canonical` supersedes the duplicate, `swap` the canonical);
it requires `confirm_duplicate_uri` equal to `duplicate_uri` so a mis-picked dropdown
cannot supersede the wrong document.
The list masks no title: it is refused 403 `field_class_not_granted` to a request a
[field class](../architecture/sharing.md#field-classes) of the namespace is hidden from.

Where a [required regression suite](regression-suites.md#a-document) covers a
document's address, a write of a new title or text is held until the suite has passing
results for it. `knowledge.upsert`, `knowledge.add`, `knowledge.restore`,
`knowledge.move` and a title change with `knowledge.update_metadata` answer 409
`CHECKS_REQUIRED` and store nothing; the refusal's `detail.held` names each held
address with the `content_sha256` results are recorded under. `knowledge.bulk_add`
writes its other entries and lists the held ones, in the same form, in
`skipped_checks_required`. A write of the title and text the document already holds,
a tag or description change and a delete are never held.

A delete is a soft delete: the rows stay, marked superseded, and `include_superseded`
reads them. Under the ClickHouse authority a write that finds, once its own row is
stored, a newer delete's row at the same `source_uri` retires its own chunks: the
address stays deleted and that write's text is not searched. A failure of that check
answers a 503 that says the document is written. A repeated `knowledge.add`,
`knowledge.upsert` or `knowledge.bulk_add` then stores a new version and retires the
first attempt's chunks. Under that authority a delete,
once its own row is stored, reads the address's live chunks again and retires those
older than its row, so a write that read the address before the delete's row and stored
its chunks after the delete's first retirement is not searched either; when that second
look fails the delete answers 503, and repeating it retires them. A delete of a source
with no document row retires only its chunks older than
`LOOM_KNOWLEDGE_ORPHAN_CHUNK_MIN_AGE_SECONDS` (never less than an ingest pass plus five
minutes), since every writer inserts a new source's chunks before its row: a younger
chunk may be a first write's still to commit, and keeps serving. No table TTL removes
them unless an operator configured one (`LOOM_RETENTION_CHUNKS_DAYS`,
`LOOM_RETENTION_DOCUMENTS_DAYS`, both 0 by default; the Postgres authority refuses the
second). The stored original stays until the `document_blob_gc` worker finds no live
document naming it: every `LOOM_DOCUMENT_BLOB_GC_INTERVAL_SECONDS` it removes, one
namespace at a time, the originals of deleted and re-uploaded documents and of documents
a retention TTL removed, so originals age out with their documents. It spares an
original written in the last `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS` (3600): a concurrent
upload of the same bytes may be about to name it. A re-upload that fails after storing
its bytes keeps the document's current download: no write deletes the original a
document names. Under the Postgres authority the sweep keeps an original a committed
write names while its live document row is still owed to ClickHouse, parked included,
and a user's erasure keeps one that another user's such commit names. Under either
authority the sweep keeps an original that an open ingestion job names: the file it was
uploaded with, the transcript it reads and the artifact it stored.

With a bucket, the min age must outlast a write from the start of its upload to its row
landing, since the store may date an object from the start of its upload. The settings
refuse a min age below this floor (906 seconds at the defaults). It is a minimum, not a
bound on every path a slow write can take (it does not count the client's reconnects or
its periodic schema check one by one), so keep the min age well above it, as the 3600
default does:

- 300 seconds for the upload: a write whose upload takes longer is refused with 503, and
  its new object, which no row names, is left to the bucket walk;
- the row insert with every retry, a describe of the table and the insert each run twice;
- a minute for reconnects.

```text
floor = 300 + 2 x (1 + LOOM_CH_REPLICA_BOUND_RETRIES)
            x (LOOM_CH_TIMEOUT_READ_S + LOOM_CH_TIMEOUT_WRITE_S + 2 x LOOM_CH_POOL_WAIT_MS / 1000)
        + 60
```

They also refuse an unbounded (0) `LOOM_CH_TIMEOUT_WRITE_S`, `LOOM_CH_TIMEOUT_READ_S` or
`LOOM_CH_POOL_WAIT_MS`, which no floor can outlast.

The floor assumes the walk's catalog read sees every acknowledged row, which holds on
one server and on SharedMergeTree. On a self-managed ReplicatedMergeTree cluster with more
than one replica, a sequential read waits only for inserts written with `insert_quorum`,
which Loom's do not use, so a replica behind a write could call its object unnamed: keep
the min age well above the floor there (the 3600 default leaves about 45 minutes), or send
every Loom process to one replica. `loom doctor` warns about this topology
(`replica_consistency`).

### Concurrent edits

Every write of a document holds its source's claim, a key per `(org, namespace,
source_uri)` that one Loom process holds at a time: `knowledge.add`, `knowledge.upsert`,
`knowledge.bulk_add` (for the entries it writes), `knowledge.update_metadata`,
`knowledge.delete`, `knowledge.bulk_delete`, `knowledge.dedup_resolve`, an ingest's
publish, `knowledge.restore`, `knowledge.move`, a dataset approval and a source's own
rewrites of its copies. A write reads the document again under the claim and stores its
rows over what it read there, so no other write of the address lands between that read
and its insert. A text write chunks, embeds and stores a new original before it takes
the claim, and holds it only for its few statements. Two writes of one address get
consecutive revision numbers under either storage authority, and the later one is live.

A write that waits more than 10 seconds for the claim stores nothing and answers 503
`OVERLOADED` with `reason: "source_busy"` and `retry_after_s: 2`; every document write
op is idempotent, so sending it again is safe. A write whose claim cannot be read
answers 503 `BACKEND_UNAVAILABLE` and stores nothing.

Every answer says what the call did:

| Op                                  | `outcome`                                                                                                                                                                                                                                        | `revision`                                                | `written`              |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------- | ---------------------- |
| `knowledge.add`, `knowledge.upsert` | `published`; with `expected_revision`, `unchanged` or `conflict`                                                                                                                                                                                 | the revision the call wrote, else the live revision       | `true` for `published` |
| `knowledge.delete`                  | `deleted`, or `unchanged` when there was nothing to delete; with `expected_revision`, `conflict`                                                                                                                                                 | `0` after a delete, else the live revision                | `true` for `deleted`   |
| `knowledge.update_metadata`         | `updated` when the title, description, tags, `auto_anchors` or `check` changed, `reindex` rewrote the chunks or `confirm` cleared a mark, else `unchanged`; with `expected_revision`, or a `confirm` over a newer change of the code, `conflict` | the live revision after the call: only `reindex` moves it | `true` for `updated`   |

`knowledge.bulk_add` answers `outcomes`, one per entry in input order, each with the
entry's `source_uri`, `outcome`, `revision` and `written`: `published`, `unchanged` for an
entry `replace` skipped or a guarded entry the document already holds, `conflict` for a
guarded entry whose revision is not live, or `refused` for an entry a required regression
suite holds, whose `refused.code` is `CHECKS_REQUIRED`. Its `written`, `unchanged` (the
entries `replace` skipped) and `skipped_checks_required` lists keep their meaning.

#### Writing over the revision you read

`expected_revision` stores a write only over the revision you read: send the `revision`
`knowledge.get` answered.

| Op                                                                   | `expected_revision: 0`                               | `expected_revision: N`                     |
| -------------------------------------------------------------------- | ---------------------------------------------------- | ------------------------------------------ |
| `knowledge.add`, `knowledge.upsert`, each `knowledge.bulk_add` entry | stores only when no document is live at `source_uri` | stores only when the live revision is `N`  |
| `knowledge.delete`                                                   | deletes nothing: a live document is a conflict       | deletes only when the live revision is `N` |
| `knowledge.update_metadata`                                          | edits nothing: a live document is a conflict         | edits only when the live revision is `N`   |

With nothing live, a guarded delete does what an unguarded one does: it retires leftover
chunks at `source_uri` and answers `deleted` when any went, else `unchanged`.

Without it a write stores over whatever is live. A deleted document keeps its revision,
so `expected_revision: 0` after a delete creates the next one. A live document no write
numbered (one stored before Loom numbered revisions) answers `revision: 0`, and no
`expected_revision` names it: a guarded write that changes it answers `conflict`. Write it
once without the field; a text write numbers it, and the writes after it can name the
revision.

```bash
loom call knowledge.upsert --namespace handbook source_uri=policies/returns.md \
  title=Returns content="Returns are accepted for 60 days." expected_revision:=6
```

When the live revision is another, the write stores nothing and answers 200 with
`outcome: "conflict"`, `conflict: true`, `written: false`, `revision` (the live revision, 0
when none is live) and `current`: the live revision's `revision`, `content_sha256`, `actor`
(who wrote it) and `written_at`. `knowledge.add` and `knowledge.upsert` add `note`, one
sentence for the agent:

```text
Not written: policies/returns.md is at revision 7 (by ci-bot (agent), 2026-12-12 10:04 UTC); you read 6. Read it again (knowledge.get) and redo your edit on it.
```

Read the document again and make the change on what it holds now. A write that finds the
conflict before it embeds spends no embedding call. In `knowledge.bulk_add` a conflicting
entry answers `conflict`, with its `current`, in `outcomes`, and the other entries are
written.

A guarded write whose title, text, description, tags, metadata and original equal the live
document's, character for character, answers `outcome: "unchanged"` with the live revision
and stores and embeds nothing, whatever revision it names: a client whose answer was lost
sends the write again and gets the revision it stored. An edit of whitespace alone is
stored. A `knowledge.update_metadata` with nothing to change and no `reindex` answers
`unchanged` too. Without `expected_revision`, a write that sends the text the document
holds is stored again as a new revision, so a reindex still runs. It keeps the document's
author and its `ingested_at`, the time its text was written; a write of new text or of a
new original takes the writer and the time of the write. A window whose embedding input (its
context and text) is unchanged keeps its stored vector under the same embedding model, so
an unchanged re-send costs no embedding call. Copies of one unchanged file that several
sources keep in a mirror reuse each other's stored vectors.

The check runs under the source's claim, on the document read there, so once every replica
runs this build, of any number of text writes that name one revision at most one is
stored, under either storage authority, and no guarded text write or delete replaces a
revision it did not name, whoever wrote that revision. A metadata edit keeps the revision
(only `reindex` moves it), so the guard does not see a title, description or tag edit made
since your read: two guarded `knowledge.update_metadata` calls that name one revision both
pass it, and a guarded text write after such an edit replaces the edited title,
description and tags with its own.

A server a release behind, during a rolling upgrade, answers without `outcome`,
`revision`, `written` or `outcomes`, which every SDK reads as null. It ignores
`expected_revision` and stores the write: it names the field in `ignored_args`, except in
a `knowledge.bulk_add` entry, which it drops in silence. Its text writes take no claim
([rolling upgrades](../architecture/rolling-upgrades.md)), so under the ClickHouse
authority one can land between a guarded write's check and its insert, and the guarded
write can then replace a revision it did not name; under the Postgres authority the
guarded write answers `conflict` instead. The checks above for a write a delete overtook
cover such a write. How the claim is held and the guard checked:
[living documents](../architecture/living-documents.md#concurrent-writes).

The Documents page sends the guard on every write of one document: an add creates only, and a
replace, an edit of details or a delete names the revision the person opened
([the dashboard](dashboard.md#document-writes-and-the-revision-you-opened)).

The Python and TypeScript SDKs check every answer: a write that sent `expected_revision`
answered without `outcome`, or a `knowledge.bulk_add` whose entry sent it answered without
`outcomes`, raises `OlderReplicaError`, a `NotAppliedError` with code
`GUARD_NOT_APPLIED`, `fields` `["expected_revision"]` and `stored` true. The write was
stored without the check: read the document back and compare it with what you meant to
write, rather than send it again. A write that sent no `expected_revision` raises nothing
([Python](../reference/python-sdk.md#errors),
[TypeScript](../reference/typescript-sdk.md#errors)).

A read-modify-write loop redoes its edit on whatever landed first, and stops when that was
a delete. An upsert replaces the title, description, tags and metadata whole, so the loop
sends the title, description, tags and metadata `knowledge.get` answered. A document at
revision 0 has no number yet, so the loop writes it once without `expected_revision`. A
renamed address answers `found: false` with `replaced_by` naming the new one, so the loop
stops there rather than write the old address back:

```python
from loom import Agent


async def append_line(bot: Agent, source_uri: str, line: str) -> int:
    """Append a line to a live document; return the revision that holds it."""
    while True:
        doc = await bot.knowledge.get(source_uri)
        if doc is None or not doc["found"]:
            raise LookupError(source_uri)
        answer = await bot.knowledge.upsert(
            f"{doc['content']}{line}\n",
            source_uri=source_uri,
            title=doc["title"],
            description=doc.get("description"),
            tags=doc["tags"],
            metadata=doc["metadata"],
            expected_revision=doc["revision"] or None,
        )
        if answer["outcome"] != "conflict":
            return answer["revision"]
```

```ts
import type { LoomClient } from "@clickhouse/loom";

async function appendLine(
  loom: LoomClient,
  scope: { org: string; namespace: string },
  source_uri: string,
  line: string,
) {
  for (;;) {
    const doc = await loom.knowledge.get({ ...scope, source_uri });
    if (!doc.found) throw new Error(`no document at ${source_uri}`);
    const answer = await loom.knowledge.upsert({
      ...scope,
      source_uri,
      content: `${doc.content}${line}\n`,
      title: doc.title ?? "",
      description: doc.description ?? "",
      tags: doc.tags ?? [],
      metadata: doc.metadata ?? {},
      expected_revision: doc.revision || undefined,
    });
    if (answer.outcome !== "conflict") return answer.revision;
  }
}
```

### How long a replaced version is kept

A replaced version's chunks stay in `loom.chunks`, listed as retired in
`loom.chunk_supersessions`. For a document whose row has the class `imported` (a synced
source's copy, a document `loom instance import` brought in, or a write that declared
`source_class: imported`), the `knowledge_retired_purge` worker deletes them. For a
document of any other class they stay until an erasure or an opt-in retention TTL
removes them. The class is the one of the document's latest write.

| The imported document | Its retired versions are deleted                                       |
| --------------------- | ---------------------------------------------------------------------- |
| is live               | `LOOM_KNOWLEDGE_RETIRED_VERSION_PURGE_SECONDS` after each was replaced |
| was deleted           | 90 days after the delete, and no sooner than that setting              |

The setting is 604,800 seconds (seven days) by default. 0 keeps every version, and a
value from 1 to 3,599 is refused. It takes effect without a restart:
`loom settings set knowledge_retired_version_purge_seconds <seconds>`. In a namespace
whose vector search method is `hnsw`, a value under seven days leaves the index rows of
purged versions unflagged until the index is built again, at most seven days later;
searches near rewritten documents then fall back to the scan.

- The live version of a document is never deleted, and neither is any version of a
  document whose row has another class, or of an address that holds no document row.
- A meeting's turn maps go with its revisions: before the chunks, the worker deletes the
  turn map of each revision an imported document no longer serves, every one below its
  live revision and, 90 days after a delete, the deleted revision's too. The live
  revision keeps its map, and so does a deleted document that `knowledge.restore` can
  still bring back.
- `knowledge.restore` brings a deleted document back for 89 days with the version its
  delete retired, so a deleted document keeps every version for 90. A pass leaves the
  versions of a document written in the ten minutes before it began, so a restore that
  lands during a pass keeps the version it made live. A document rewritten more often
  than that keeps its replaced versions until a pass begins ten minutes after a write.
- A purged version is gone from `knowledge.get` with `revision`, from the `revisions`
  of `knowledge.inspect`, and from a read with `known_as_of`: in a namespace that
  holds a document of class `imported`, a time older than the setting lists the
  `retention_window` gap
  ([reading a document at a past time](#reading-a-document-at-a-past-time)). A
  namespace whose imported documents were all written again under another class lists
  no gap once ClickHouse has merged their rows.
- The worker runs hourly and in bounded passes
  ([Deletes and mutations](../architecture/clickhouse.md#deletes-and-mutations)): a
  pass sends at most 16 lists of deletes, each for one namespace. A list of versions
  sends one delete statement to the chunks and one to the retirement rows, and up to
  two to the postings; a list of turn maps sends one to the turn maps and counts
  against the same 16. Before each batch's deletes a pass ends while a mutation of the
  chunks, the retirement rows or the turn maps is unfinished. After a pass that stopped
  at that bound or at its time budget, the next one starts
  `LOOM_KNOWLEDGE_RETIRED_PURGE_BEHIND_INTERVAL_SECONDS` (300) later, so a backlog
  leaves at up to 192 lists an hour. Its pass record on
  `/v1/admin/workers.status` counts the versions it read, purged and kept, and the turn
  maps it deleted (`turn_maps_purged`).

### Reloading a corpus

A script that loads a corpus from another system runs again when a load was cut off or
the source changed. It sends the same batches to `knowledge.bulk_add` with
`replace: true`:

```python
out = await agent.knowledge.bulk_add(entries, replace=True, source_class="imported")
out["written"]  # the entries stored, each with its new doc_id
out["unchanged"]  # the source_uri of each entry skipped
```

For each entry the op does one of two things:

- **Skips it** when the live document at its `source_uri` has the same title,
  description, content, tags and metadata (`source_link` and `source_modified_at`
  included) and the address serves that document's chunks alone. Nothing is embedded or
  written for it, and its `source_uri` is listed in `unchanged`. A batch of only such
  entries writes nothing and answers every address in `unchanged`.
- **Replaces the document** otherwise, as `knowledge.upsert` does: the new version is
  written, then the earlier versions at that address stop being searched, under both
  storage authorities. A change to the title, a tag or the source link alone is a
  replacement. So is an entry whose address still holds an earlier version's live
  chunks beside the current one's, which a cut-off replacement or a write of a build one
  release behind leaves.

Only the addresses a batch names are touched: a document the reload no longer names
stays until `knowledge.delete` or `knowledge.bulk_delete` removes it. The op refuses a
change to the `source:*` tags or `source_*` metadata of a document a source's sync wrote,
as every other write does, and then writes no entry of the batch.

A repeat of a call whose answer was lost is safe: the entries that landed are unchanged
and the rest are written. A 503 that says the document is written means the new version
is stored and a retirement of chunks at its address did not finish; the repeat finishes
it. Loads of one address that run at the same time store one after another under its
claim ([concurrent edits](#concurrent-edits)), and the later one's version is live.

Without `replace` the op adds each entry as `knowledge.add` does and `unchanged` is
empty. While a rollout serves two builds, a server that does not know the field adds
the entries without replacing and names `replace` in `ignored_args`
([rolling upgrades](../architecture/rolling-upgrades.md)).

### Restoring a deleted document

`knowledge.restore` undoes a `knowledge.delete` or `knowledge.bulk_delete`. On the
dashboard, the notice that a delete on the Documents page raises carries Undo, which calls it for the
namespace the delete ran in. A delete lists the document's live chunks as retired in
`loom.chunk_supersessions` at the time it stamps on the document row; restore removes
those rows and writes the document row back live, so the deleted revision and its chunks
are live again. `restored: true` comes with `chunks_restored`, the chunks searchable now,
and `original`: `kept` (the stored original downloads again), `gone` (the sweep had
removed it, so the restored document has none) or `none`. Otherwise `reason` says why:

| `reason`            | Meaning                                                                                                                                                                                                                                             |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `not_found`         | The namespace holds no document at this `source_uri` (never written, or removed by an erasure or a retention TTL).                                                                                                                                  |
| `live`              | Nothing to restore. `doc_id` and `revision` name the live version, which may be a later write.                                                                                                                                                      |
| `revision_mismatch` | The deleted document is not at `if_revision`.                                                                                                                                                                                                       |
| `not_restorable`    | A delete did not retire it (it has no chunks), an erasure reached its original or one still covers it, or it is a copy whose source now keeps its copies in the namespace's mirror ([switching who reads a source](#switching-who-reads-a-source)). |
| `expired`           | The delete is more than 89 days old.                                                                                                                                                                                                                |
| `purged`            | The document was removed for privacy and its versions and copies deleted for good; `purge_cause` says why.                                                                                                                                          |
| `moved`             | A move took it to another namespace, its one restore point: a restore here would leave it live in both. `moved_to` names it when the caller reads it.                                                                                               |

With `purged`, `purge_cause` names what removed the document (`retention`,
`store_deleted`, `rule`, `channel_change`, `optout`, `erasure`, as a speaker erasure
purges a deleted transcript that held the person, `credential_revoked`, as a Slack
source whose token stayed revoked purges its copies, or `excluded_author`, as a chat
source removes a thread only authors it leaves out wrote, or one no person wrote in under
its bot thread rule), `purged_at` when it
was purged (when it was removed, while the purge is still to run), and `doc_id` the
removed document. Restore answers it whether or not the purge has run yet,
and before `not_found` when no row is left. A removal a legal hold deferred answers
nothing: the document restores as any deleted one
([decision lineage](../architecture/decision-lineage.md#purge)).

Under the Postgres authority a delete that a restore of ClickHouse older than the restore
horizon brought back has no text left in either store, so it answers `not_restorable`
([backups](../operations/backup-and-recovery.md#the-postgres-journal-and-a-clickhouse-restore)).

Restore asks for the signature a delete leaves (chunks of the document's revision,
listed as retired at the row's own `superseded_at`) and reads the erasure ledger
(`loom.erasure_requests`) before and after it writes, so it never brings back what an
erasure reached. The ledger keeps a request 90 days, so a restore reaches deletes of the
last 89. `if_revision` restores only when the deleted document is at that revision
(`knowledge.get` with `include_superseded=true` reads it). Restore takes the source's
claim, as every write of the source does ([concurrent edits](#concurrent-edits)), and
refuses with `PRECONDITION_FAILED` when the document changed between its read and its
write; calling it again is safe. Under the Postgres authority it also answers
503 `BACKEND_UNAVAILABLE`, and calling it again is safe too, while a publication of the
source may still land (the delete's retirement of the chunks, or any earlier write's:
until its delivery lands, a parked one until an operator retries it, and for the insert
bound after the delivery worker finished one it took over), and when a write-back that
committed could not publish and was taken back. A document whose source URI or writer's
id holds text Postgres cannot store (a NUL character, a lone surrogate) is refused there
with 422 `VALIDATION_FAILED` before anything is brought back ([storage
authority](../architecture/storage-authority.md#knowledge-documents)). Datasets
published from the document were deleted with it and stay deleted, and the sweep may
have removed its original or an ingested file's extraction artifact; ingesting the file
again brings both back. A document a source sync retired is retired again by the next
sync if the source no longer lists it. How restore orders its reads and writes against
erasures, other writes and the sweep, and the cases it cannot take back: [failure and
recovery](../architecture/failure-and-recovery.md#knowledge-restore).

A restore removes the delete's retirement rows, so after it the chunks alone no longer
say the document was ever deleted. Each call that answers therefore writes one
`knowledge.restore` audit row itself. For a restore it holds `source_uri`, `revision`, `deleted_at` (when
the delete was stamped) and `restored_version` (the version the restore wrote), and it
is written before the first write of the restore: when the row cannot be written the
call answers 503 `BACKEND_UNAVAILABLE`, nothing is restored, and calling it again is
safe. A call that restores nothing records `restored: false` with its `reason`. A read
at a record time between `deleted_at` and the restore answers the document as deleted.

A restore also brings back the decisions mined from the document that the decision
cascade retired when it was deleted, within 14 days of their retirement, after the
document is live again: `decisions_restored` counts them in the namespaces the caller
may read, and `decisions_not_restored` counts those that stay retired: `replaced` (a
newer row or another writer's took the key, or a person deleted, blacklisted or
redacted its text since) and `expired` (retired more than 14 days ago). A decision whose
restore failed counts in neither: the answer notes the degradation `decisions_deferred`,
and the `decision_cascade` worker restores it within the 14 days. A decision purged
after a privacy removal never comes back.

Before a delete, `knowledge.inspect` with `decisions_of` (up to 50 addresses) answers,
per address, the decisions a removal would retire or purge (`decisions_unfrozen`) and
those it would keep because a person stood behind them (`decisions_frozen`); it reads
no other section.

`knowledge.list` with `deleted_only: true` lists the namespace's deleted documents a
restore can still bring back, newest deletion first, with `uri_prefix` and `cursor`; a
document removed for privacy is not listed. It combines with no filter, order or
delimiter but `uri_prefix` (`VALIDATION_FAILED`, reason `filter_combination`). Each row
carries `deleted_at`; `deleted_by`, the person whose delete, move, exclusion or source
removal deleted it, answered to the namespace's writers ('' for other callers and for a
sync's own delete); `deleted_source`; `moved_to`, for a moved document the namespace it
went to when the caller reads it; `decisions_retired`, the decisions the cascade
retired for it; of those and the ones it has not retired yet, `decisions_restorable`,
the ones a restore now brings back, with `decisions_restorable_until` and
`decisions_restorable_ids` (at most 50); and `deleted_reason`, the first that holds:

| `deleted_reason` | Meaning                                                  | Restore                                                                                          |
| ---------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `excluded`       | Its source's exclusion list names it (`deleted_source`). | Let it back in: `knowledge.source.exclude` with `remove`; a restored copy is deleted again.      |
| `moved`          | A move wrote it to another namespace.                    | None here: `knowledge.restore` answers `moved`. Restore it, or move it back, from where it went. |
| `person`         | A person deleted it.                                     | `knowledge.restore`.                                                                             |
| `source_retired` | Its source was removed with its documents.               | `knowledge.restore`.                                                                             |
| `store_retired`  | Its source no longer lists it, or its sync deleted it.   | `knowledge.restore`; the source's next sync may delete it again.                                 |
| `copy_expired`   | Its source's connection expired or lost access.          | `knowledge.restore`; the source's next sync may delete it again.                                 |
| `""`             | Nothing read says why.                                   | `knowledge.restore`.                                                                             |

`loom docs deleted [PREFIX]` prints the list, one line per document with why it was
deleted and what a restore brings back, then the `loom call knowledge.restore` command
that restores it, the `loom call knowledge.source.exclude` command that lets an excluded
copy back in, or for a moved document that it is restored, or moved back, from the
namespace it went to (named when the caller reads it);
`--cursor` continues from the `more:` line it prints. A printed
command names the `--server`, `--profile` and `--org` the listing was run with. It exits
0 when a document was listed, 1 when none was, 2 when it could not run.

### Reading a document at a past time

`loom.chunks` keeps the chunks of every ingestion and `loom.chunk_supersessions` when
each was retired, so the passages a namespace served at a record time can be read
again. The retired versions of an imported document are kept for a window
([how long](#how-long-a-replaced-version-is-kept)). Documents have one clock, the
record time: `knowledge.get` and `knowledge.search` read a document at `known_as_of`, and
take no `as_of` for it; `links.as_of` dates the links a read serves, not the document.

```bash
curl -s "$LOOM_BASE_URL/v1/knowledge.get" -H "Authorization: Bearer $LOOM_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"source_uri": "doc://runbook", "known_as_of": "2030-01-01T09:00:00Z"}'
```

- **`knowledge.get` with `known_as_of`** answers the document as the namespace held it
  then. `as_recorded` is `exact` when the document has not been written since: the
  answer is today's read. It is `identified` when it has: the full text of an earlier
  ingestion is not stored, so `content` is null and `passages` holds the chunks of the
  ingestion that was live then, in order, each with its `section_path`, `doc_version`
  and `revision`; `title`, `description`, `tags` and `metadata` are today's.
  `doc_version` and `recorded_at` name that ingestion, `since` is `current`, `changed`
  or `deleted`, and `superseded_at` is when it was retired. A document deleted since is
  returned by its address with `since: "deleted"` and without title, description, tags
  or metadata. A document not yet written, or deleted at the time asked, answers
  `found: false`.
- **`knowledge.get` with `revision`** answers the passages of the ingestion that
  recorded that revision, with the same fields. It is not combined with `known_as_of`.
  The block names that ingestion's record time and lists `pending` while it is inside
  the settle window.
- **`knowledge.search` with `known_as_of`** searches the passages live then in the one
  namespace, with today's model, statistics and reranker. Each hit carries
  `doc_version`, `recorded_at`, `since` (`current` or `changed`), `superseded_at` and
  `restored_since`, and its `title` is today's. A document deleted since is not found
  by meaning; read it by its address. The search reads the passages stored under
  today's embedding model. When a document it could return was live then with passages
  under another model, the block lists `cut` and names no document: `knowledge.list`
  gives the addresses, and `knowledge.get` with the same `known_as_of` reads each
  ([another embedding model](memory/past-time-reads.md#documents)). Its legs apply no
  source or creation-date filter: `sources`, `kinds` and `date: "created"` are refused
  beside it with `PAST_TIME_UNSUPPORTED`, as `namespaces`, `order: "recent"` and the
  other options it cannot honour are ([refusals](memory/past-time-reads.md#documents)).
- **`restored_since`** marks a document that was restored after the time asked by a
  build that recorded no delete time: it may have been deleted then.
- **The block.** `knowledge.get` answers it as `history_coverage` (`extraction` on that
  op says how much of a file's text was extracted) and `knowledge.search` as `coverage`.
  It names `documents` at `identified` with `retained_from`, the oldest stored
  ingestion of the namespace, and what in the answer is today's: the access check, for
  the passages of a `knowledge.get` the title, description and tags, and for a search
  the title, tags, ranking and vectors. The gaps and what each means:
  [past-time reads](memory/past-time-reads.md#documents).
- **What is never returned.** A chunk an erasure stamped, a document an unfinished
  erasure may cover, a mirrored copy (it keeps no history and answers at level `none`),
  and the original file. Access is the caller's access now.

`knowledge.inspect` lists each document's ingestions as `revisions`, newest first and
at most 50: `doc_version`, `revision`, `recorded_at`, `retired_at` (null while live) and
`passages`. With `source_uri` the report is of that one document, live or deleted
(`deleted_at` is then set), and every other section is named in `skipped` as not read.

`loom history document <source_uri> --namespace <ns> --known-as-of <time>` prints the
title, the marks and the passages, `--revision <n>` one revision, and `--revisions`
the list; `loom history search <query> --documents --known-as-of <time>` prints a hit a
line. Each ends with the coverage sentence and exits 3 under `--fail-incomplete` when
the block is missing or has a gap. In the dashboard, the Documents page's **Dates** button shows
"As recorded at" beside the date range. They open by themselves when either comes into
force, and the button shows filled while one is in force; folded, a time in force keeps
its field and coverage, and a refused range its fields. With a time set, **Find a
passage** and a document's panel read at that time, the panel marks a document
"changed since", "deleted since" or "may have been deleted then", and the write
actions are unavailable. The panel lists the document's **Revisions**; choosing one
opens it.

### Moving documents

In the dashboard, **Move to…** on a document row or selection offers the collections the
person writes, **My files**, and the namespace picked at the top when the person adds
documents there; never the place the documents are in. It moves the
documents: each document lives in one place. Before confirmation it says who can read
them at the destination. In **All documents** or an everywhere search, a selection
must come from one place; each row uses its own place. Cancelling before confirmation
leaves the documents where they are.

`knowledge.move` moves up to 50 documents a call from `namespace` to `to_namespace` in the
same org: a collection, `@me` (an end user's own collection) or a namespace. The caller
needs writer on both; one it cannot write answers `found: false` and moves nothing, so the
answer never says whether a collection it cannot reach exists. With sign-in on, a
`namespace` with a [default label](../architecture/labels.md#default-label) moves nothing
out, refused with 422 `VALIDATION_FAILED`, reason `source_labelled`: a moved document keeps
its own label, which never names the namespace it leaves. Each document is written in
the new place with its chunks and their vectors (nothing is embedded again), its original
file and its extraction artifact (stored again there: an original belongs to its namespace's
sweep and erasure), its tables, a meeting's or chat's turn map, its title, description,
tags, author and date, as the next revision of its source there. It then takes the sharing of the place it went to. Where it
was, it is deleted, and `knowledge.restore` there answers `moved`, since a restore would
leave it live in both places: the place it went to is its one restore point. Deleted there
later, it is restored from that namespace's Recently deleted; live there, a move back
brings it back.

Each source answers on its own: `moved: true`, or a `reason`:

| `reason`     | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `not_found`  | No live document has this source in `namespace` (one already moved answers this on a retry).                                                                                                                                                                                                                                                                                                                                                   |
| `exists`     | Another document with this source is live in `to_namespace`; nothing is overwritten.                                                                                                                                                                                                                                                                                                                                                           |
| `synced`     | A [document source](#document-sources) wrote it, and its next sync would write it back.                                                                                                                                                                                                                                                                                                                                                        |
| `busy`       | Another write of the source or the place holds it or took it since it was read, a publication or an ingest of it is still to land, its original was refused by the object store, its claim was cut off, or its copy did not finish and was taken back; a cut-off can leave it in both places; try again shortly.                                                                                                                               |
| `erased`     | An erasure that has not finished may reach the document or the place it goes, or an erasure that skipped a document under legal hold still waits on the document's address or on the one it would take ([documents under legal hold](#documents-under-legal-hold)); the document stays where it was.                                                                                                                                           |
| `suppressed` | The place it goes keeps out a person's words this meeting or chat holds ([a speaker erasure](memory/retention-and-erasure.md#erasing-a-persons-words)): the copy would need its text or title changed, which a move cannot do. A document of any kind is refused too when an erasure there deleted the document at its source whole and its text still names the person. `suppression_entry` names the entry; the document stays where it was. |

A document with a label set, entries or any removal refuses the whole call with 422
`LABELLED_COPY_REFUSED`, and nothing moves: its copy would be stored in `to_namespace`
itself and served to every reader there, whatever its label allows. The refusal names each
such document (`labelled`). A document stored in the namespace's derived shadow answers
`not_found`: the move reads only `namespace` ([labels](../architecture/labels.md)).

A move takes the source's claim in both namespaces, as a restore does in one. It writes the
new place first and deletes the old one last, so a move cut off between the two leaves the
document in both places, never in neither; moving it again finds its copy there (the same
text, title, description, tags, metadata, author, ingest time and tables) and only deletes
the old one (after writing the copy again if it lacks chunks or tables), while an edit of
either since makes the copy another document, which answers `exists`, as does a copy with
its tables gone that serves more chunks than the source (writing over it would serve less).
A source whose own move fails (its claim held or cut off, a write of it meanwhile, its
original refused by the object store) answers `busy`, and the others still move; a failure
of the call itself is answered once every source has. An erasure registered while a move
runs takes the copy back before the delete and answers `erased`: an `erased` document is
always still where it was. A meeting or chat moved into a namespace with speaker
suppression entries gets the entries applied to its turn map; one whose text or title they
would change answers `suppressed`, and one a legal hold there covers moves whole, with a
wait row for the hold's release. A meeting moved into a namespace with an
[attribution opt-out list](namespaces-and-sharing.md#attribution-opt-out) moves as it is
and is rewritten right after the call, each listed person's turns read as `Participant`.
The SDKs retry `knowledge.move` after a lost answer with the same
Idempotency-Key, and the server replays the first answer; a retry without the key, or one
the replay cache cannot answer under the ClickHouse authority, runs the move again, and a
document that moved the first time answers `not_found`. Under the Postgres authority each of
the two writes is its own commit. The ordering and what a cut-off move leaves are in
[failure and recovery](../architecture/failure-and-recovery.md#knowledge-move).

### Documents under legal hold

A namespace admin can keep documents from being deleted or moved while a matter is open
([legal holds](./memory/retention-and-erasure.md#legal-holds)). While a hold covers a
document:

- `knowledge.delete`, `knowledge.bulk_delete`, `knowledge.move` and
  `knowledge.source.exclude` answer 423 `LEGAL_HOLD`. A bulk delete or a move with any
  held document writes nothing, and `detail.held` names every held address of the call,
  so the caller can leave them out and send the rest again.
- `knowledge.add`, `knowledge.upsert`, `knowledge.bulk_add`,
  `knowledge.update_metadata` and `knowledge.ingest` answer 423 when they would drop the
  document's `source:<name>` tag, which the hold covers it by. Keep the tag in the write.
  An ingest job whose publish would drop it fails with `error_code` `legal_hold`. A
  `knowledge.move` whose copy would replace a held deleted document at the same address
  in the destination without that document's `source:<name>` tags answers 423 too, and
  its message names the deleted document and the destination, as `detail.namespace` does.
  One that keeps the tags answers `erased` for a document whose address in the
  destination an erasure waits on.
- A sync leaves a held document that is gone from its source as it is, and a removed
  source's retirement skips held documents.
- An interrupted `knowledge.restore` of a held document stays restored.

When the holds can't be read, these calls answer 503 `HOLDS_UNREADABLE` and change
nothing. A namespace admin's refusal names the holds; anyone else's, and that of a request
narrowed to an audience, says a namespace admin preserves the document.

A move checks again under each document's claims. A hold placed while it runs, or holds
it can't read then, refuses that document alone: the call answers 423 or 503 for it, its
words count what moved, and every other document it moved stays moved, named in
`detail.moved`.

An erasure that skipped a held document waits on its address
([erasures](./memory/retention-and-erasure.md#legal-holds)). Once no hold keeps the
document, the erasure runs for it within 15 minutes; until it has, `knowledge.move`
answers `erased` for that document unless a hold refuses the call first (423), and for
one that would take its address from another namespace, and each stays where it was. When
the waiting erasures can't be read, the move answers 503 `HOLDS_UNREADABLE` for that
document alone, with the documents it moved in `detail.moved`.

## Collection document counts

The Documents page's collection tree shows how many live documents each collection holds
directly; documents in child collections count beside those children. Zero means the
collection has no live documents. A dash means the count is unavailable, and an ellipsis
means it is being refreshed. Adding, moving, deleting or restoring documents refreshes
the counts. Counts read the same document metadata as the document list, so a write
awaiting publication can take a moment to appear.

Clients request counts with `include_document_counts=true` on
[`collection.list`](../reference/operations/collection.md#collectionlist).

## Ingesting files

`knowledge.add` takes text the caller extracted. A file Loom should extract goes in two
steps, so the bytes never travel as base64 inside JSON and extraction never holds a
request open:

1. **`POST /v1/knowledge.upload?org=&namespace=&filename=`** with the file as the raw
   body (writer role; `sha256=` and `content_type=` optional). The bytes are stored as an
   original (where originals are stored, below) and the answer is a `201` with the
   scoped `upload_id`, `sha256`, `size`, the `format` its name and `content_type` give
   and `expires_at` (`LOOM_KNOWLEDGE_UPLOAD_TTL_SECONDS`, a day by default). A body over
   `LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES` (64 MiB) is `413`, bytes that do not hash to the
   `sha256` sent are `422 CHECKSUM_MISMATCH`, and a legacy Office name (`.doc`, `.xls`,
   `.ppt`) is `415 UNSUPPORTED_FILE`, before anything is stored. The server does not
   read the bytes to type them: content that is another format than its name is refused
   at ingest (`format_mismatch`).
2. **`knowledge.ingest`** with that `upload_id` and the `source_uri` to publish under
   (title, description, tags, metadata as for `knowledge.add`). Only the caller who
   uploaded the file can ingest it. Options say what a file cannot: `format`,
   `encoding`, `sql_dialect`. `expected_revision` publishes only over that revision
   (0: no live document), and `allow_partial` publishes an extraction that lost part of
   its source instead of failing it. The answer is the job's `ingestion_id`, `pending`.

The `knowledge_ingest` worker then sends the original's bytes to the extractor service
its format is routed to, which returns the extraction artifact the server checks as
untrusted input ([document extraction](../architecture/document-extraction.md)); the
server parses nothing itself but a transcript upload, which it converts ([transcript
uploads](#transcript-uploads)). It stores the artifact, cuts structural chunks, embeds
them (a window whose input a live chunk at the source's address holds under the same
model keeps that vector, as does one a live chunk elsewhere in the namespace holds when at
most 16 windows are still missing and the namespace is small enough for that read: [vector
cost](../architecture/failure-and-recovery.md#vector-cost)) and publishes the next
**revision** of the source: chunks first, then the
document row, then the earlier version's chunks retired. A document row carries its
`revision`, `format`, `parser` and extraction coverage, which `knowledge.get` returns
as `extraction`; each
chunk's `chunk_metadata` carries its `locator` (line span, char span, TOML key path, PDF
page or deck slide span, sheet and row span) and block ids, and its `keys` the exact
names it defines or reads. Text writes (`knowledge.add`, `upsert`) number revisions too.
Ingests of one source run one at a time, in the order they were asked, so
`expected_revision` guards an ingest against another, and every write of a source
numbers its revision under the source's claim ([concurrent edits](#concurrent-edits)), so
each revision number is taken once under either storage authority. Under the Postgres
authority a write also commits over the version it read, and one that a write of a
server a release behind overtook during a rolling upgrade is refused with 409
`PRECONDITION_FAILED`
([storage authority](../architecture/storage-authority.md#knowledge-documents)). An
ingest a later write of the source overtook (a text write, a metadata edit or a delete)
fails `revision_conflict`.

`knowledge.ingest_status` follows a job: `pending`, `processing` (with its `stage`:
`transcribe` for audio and video, then `parse`, `embed`, `publish`), then `ready`,
`partial`, `failed` or `cancelled`, with the coverage, the parser's warnings, the chunks and revision published, and `retrieval`
(`ready` once the document is searchable). A job's record is kept for 30 days after its
last change, an upload's for 7 days after it expires. A failed job names why in
`error_code`:

| `error_code`            | Means                                                                                                                                                                                                  |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `format_unavailable`    | no configured extractor takes the format (none routed, it does not declare it, or it answers `format_unavailable`)                                                                                     |
| `unsupported_format`    | an `options.format` Loom does not know, or bytes of no format the extractor reads                                                                                                                      |
| `format_mismatch`       | the declared or named format is not what the bytes are                                                                                                                                                 |
| `corrupt`               | the file is damaged, or the extractor's parser fails on it                                                                                                                                             |
| `timeout`               | the extraction took longer than the extractor allows                                                                                                                                                   |
| `resource_limit`        | the extraction passed the extractor's memory or output limit, or the artifact the server's `LOOM_DOCUMENT_EXTRACTOR_MAX_ARTIFACT_BYTES`                                                                |
| `encoding`              | the text is not valid in its encoding; declare it in `options.encoding`                                                                                                                                |
| `invalid_option`        | an unknown encoding or SQL dialect                                                                                                                                                                     |
| `incomplete_extraction` | coverage is incomplete and `allow_partial` was off                                                                                                                                                     |
| `no_text`               | the file holds no text to index                                                                                                                                                                        |
| `transcript_invalid`    | a transcript upload breaks its format; `error_message` names the field first (`turns[3].end: ...`)                                                                                                     |
| `too_large`             | the original is over the extractor's `max_bytes`, or it cut more chunks than `LOOM_KNOWLEDGE_INGEST_MAX_CHUNKS`                                                                                        |
| `no_extractor`          | no transcriber of the deployment takes the audio or video format ([audio and video uploads](#audio-and-video-uploads))                                                                                 |
| `too_long`              | the audio or video is longer than the length bound this deployment transcribes                                                                                                                         |
| `no_speech`             | the audio or video holds no speech                                                                                                                                                                     |
| `stt_unpriced`          | the transcriber is a remote endpoint and `LOOM_KNOWLEDGE_STT_PRICE_PER_MINUTE_USD` is unset                                                                                                            |
| `revision_conflict`     | the live revision is not `expected_revision`, or a later write of the source landed after this ingest began to publish                                                                                 |
| `checks_required`       | a [required regression suite](regression-suites.md#a-document) holds the text; `error_message` names the hash to record results for                                                                    |
| `legal_hold`            | the publish would drop a `source:<name>` tag of a [held document](#documents-under-legal-hold); keep the tag                                                                                           |
| `suppressed`            | a [speaker erasure](memory/retention-and-erasure.md#erasing-a-persons-words) deleted the document at this source whole, and this text still names the person; `error_message` names the keep-out entry |
| `original_gone`         | the upload's bytes are no longer stored                                                                                                                                                                |
| `retries_exhausted`     | the extractor, a provider or a store failed `LOOM_KNOWLEDGE_INGEST_MAX_ATTEMPTS` times (`retrying` before)                                                                                             |
| `invalid_artifact`      | the extractor answered with an artifact that breaks the contract                                                                                                                                       |
| `refused`               | the extractor refused the source with a `4xx` that names no contract code                                                                                                                              |
| `internal`              | a defect; the log line has it                                                                                                                                                                          |

A transient failure (an extractor that cannot be reached, times out, or answers a `5xx`,
`408`, `429` or another status that is neither a result nor a refusal; a provider or a
store outage) puts the job back with a doubling delay (at most an hour); a source the
extractor refuses, or an artifact that breaks the contract, fails at once with its code. A
pass runs one due job, one source's jobs in order and namespaces in turn, and is cancelled
after `LOOM_KNOWLEDGE_INGEST_MAX_PASS_SECONDS` (15 minutes); a job cut off there, or by a
process that stopped, runs again from its start and counts the attempt. A job that fails,
or is cancelled, publishes nothing, so the earlier revision keeps serving.
`knowledge.ingest_cancel` stops a pending job at once and a running one before it
publishes; a job past its publish check finishes, and so does a published transcript's
job that waits to write its turns (`turn_map_retrying`). The reference extractor reads
Markdown, HTML, plain text, SQL, TOML, CSV, PDF (as laid out, its tables typed like a
sheet's, and a scanned page read with OCR; an extractor without OCR leaves it partial, so
the job needs `allow_partial`), DOCX, PPTX (a whiteboard photo read with OCR), XLSX (a
table of each sheet, and its rows as passages) and Parquet (a table, a decimal's digits
kept; its dataset holds them as [Datasets](#datasets) says); any unit of a tabular file
the extractor could not read, or a capability it lost, such as a table cut at its budget,
a workbook saved without its formulas' values or a Parquet column of bytes, makes the job
partial, and it needs `allow_partial`: see
[tables](../architecture/document-extraction.md#formats-in-the-reference-extractor);
another format fails `format_unavailable` until an extractor that declares it is
configured. `knowledge.formats` lists every format with the extensions and media types
that select it, `max_upload_bytes` and the extensions the upload refuses, so a client can
say before sending a file whether it will be read. A format's `available` is true when an
extractor a file of it can go to declares it, and false when none does (an ingest fails
`format_unavailable`). It is null while that service cannot be read: a listing waits at
most 5 s for each service's capabilities (cached a minute), and one it could not read is
not asked again for up to a minute, until a capabilities read of it succeeds; an ingest
sent meanwhile waits for the service and retries. `knowledge.update_metadata` with
`reindex=true` refuses an ingested document (its chunks come from the artifact): ingest
it again to re-index it. A chunk's context (the title, description and section breadcrumb
both search legs read) is filled as for `knowledge.add`.

The Python and TypeScript SDKs run the two steps (TypeScript: `loom.knowledge.upload`,
`waitForIngest` and `ingestFile`, in the [TypeScript SDK
reference](../reference/typescript-sdk.md#files)). In Python,
`agent.knowledge.upload(data, filename)` sends the bytes with their `sha256`,
`agent.knowledge.ingest(upload_id, source_uri=...)` starts the job, and
`agent.knowledge.wait_for_ingest(ingestion_id)` polls `knowledge.ingest_status` until the
job ends (a `TimeoutError` after `timeout_s`, 600 by default, with the job still running),
less often while the job is in its `transcribe` stage, up to `max_poll_s` (30) apart.
`agent.knowledge.ingest_file(path)` does all three for a local file, named
`file://<absolute path>` unless `source_uri` says otherwise; it waits 600 seconds for a
document and longer for [audio or video](#audio-and-video-uploads):

```python
status = await agent.knowledge.ingest_file("specs/q3.pdf", tags=["rfc"], allow_partial=True)
print(status["state"], status["revision"], status["coverage"])
```

### Retrying a failed job

A failed job records whose fault the failure was in its `failure_class`: `item` for the
file's own (a refusal, a broken artifact, a text no extractor reads), `dependency` when
the embedder, an extractor or a store did not answer. A dependency failure is checked
before it is charged: the worker asks the dependency once (the embedder with a probe,
the extractor service that failed for its capabilities, ClickHouse, Postgres and the
document bucket for a trivial answer, each but the embedder within 5 seconds), and while
it does not answer, the job goes back to `pending` with its attempt refunded,
`error_code` `dependency_hold`, and its next try at the hold's end. The hold starts at
30 seconds and doubles to at most 5 minutes while the dependency stays down. An embedder
or store hold stops the ingest worker until it ends, and the transcribe worker goes on.
An extractor service that does not answer, a document extractor or a transcriber, holds
only the jobs and sync files routed to it: every other job and sync goes on. The job
whose call found it down waits with `dependency_hold`. The other jobs routed to it stay
`pending` as they were queued, with no call and nothing written: the queue leaves them
out by the format and media type each job was queued with, so however many jobs wait for
the service, in one namespace or many, a due job routed elsewhere runs at the next pass.
Once the hold ends, one job asks the service again, and the others wait for any answer
from it, a refusal or a busy answer included; a service still down, at that job's call
or at the capabilities read a transcription makes first, is held again for twice as
long. A job held after its call reached the service keeps its attempt, since that call
may be what knocked the service out, and a transcription's may be paid for whatever
became of it, so `LOOM_KNOWLEDGE_INGEST_MAX_ATTEMPTS` bounds such jobs; one whose
service could not be reached sent nothing and gets its attempt back. A dependency that
answers the check charges the attempt as any failure does, so a job that only fails on a
working dependency still reaches `retries_exhausted`. An extractor that refuses the
server's credential is the deployment's configuration, not an outage: the job is
charged, as for a format no extractor takes.

`knowledge.ingest_retry ingestion_id=<id>` runs a failed job again from its stored
upload: nothing is uploaded again, the job keeps its id and its writer, and its attempts
start over. A namespace administrator's call, audited. A job in any other state is
answered as it stands (`retried: false`), so a second call queues nothing. It is refused
with 409 `PRECONDITION_FAILED` and a `reason`: `cancel_requested` for a cancelled job,
`original_gone` once the upload is no longer stored, and `superseded` when the document's
text was written, or the document deleted, after the job was submitted, which the older
file would overwrite or bring back; ingest the file again then. A write that keeps the
document's text (a metadata edit, with or without `reindex`, `loom rechunk`, a save of
the same text with no new original) keeps `ingested_at` and does not refuse the retry.
A draft's publish stores the time of the publish, whatever its text, and refuses it. An
id that names no
job of the namespace answers `found: false`. The dashboard's failed upload, in Add
document and in a batch upload's rows, shows the job's `ingestion_id` with **Copy**; for
a namespace admin it adds the `loom call` line to retry it later, and Add document a
**Retry** button, and for anyone else it says an admin of the namespace can retry it. A
batch upload's **Retry failed** sends its failed files again.

### Transcript uploads

A meeting transcript a speech-to-text vendor produced is uploaded as a `.vtt` file or a
`.transcript.json` file (Loom's JSON form, which keeps each word's confidence), through
the same two steps; the dashboard's **Add document** reads both names. The server
converts them itself, so no extractor is asked and `knowledge.formats` lists
`transcript` as available. The text is laid out as a [recording
source's](#a-recording-source) transcript, one section per five minutes and a paragraph
per speaker turn, and the job writes the transcript's turn map beside it, so a search hit,
`knowledge.get` and `context.pack` name who spoke and when as they do for a synced
meeting. A `.vtt` upload reads exactly as the same file synced from the meeting store.

Words the vendor scored below `LOOM_KNOWLEDGE_TRANSCRIPT_LOW_CONFIDENCE` (0.6) are
reported beside the text, never changed in it: a hit's `discussion.low_confidence_spans`
gives each one's char range and offset in the recording, agent text prints them on a line
after the passage (`Low-confidence words, check the recording: Rusk at 12:40 into the
recording`), `loom docs cat --turns` prints them under each turn, and the Documents page marks
them in the text. The marks are made when the transcript is stored: a new threshold
applies to transcripts ingested after it. A file that breaks the format fails
`transcript_invalid`, naming the field. A turn map that could not be written with the
document is written by the job's next attempt (`turn_map_retrying` while it waits, the
document already served); past `LOOM_KNOWLEDGE_INGEST_MAX_ATTEMPTS` the job ends `ready`
and the document cites its 5-minute sections. The format, the `.vtt` rules and recipes
for converting a vendor's output are in [transcript
uploads](../guides/transcript-uploads.md).

### Audio and video uploads

An audio or video file (the names and media types `knowledge.formats` lists under `audio`
and `video`) goes through the same two steps, and `knowledge.ingest` takes its
speech-to-text options in `transcription`: `language` (a tag such as `en` or `pt-BR`, or
`auto`), `diarize`, `vocabulary` (at most 100 terms), `participants` (names and emails,
never matched to a speaker label), `recording_link` and `started_at`. On any other file
they have no effect and the answer names them in `ignored_args`. The ingest answers `503
rollout_incomplete` until every live replica runs a build that transcribes, and writes no
job before then.

The `knowledge_transcribe` worker runs these jobs beside the ingest queue, so an hour of
audio never holds up a Markdown file. It sends the stored media to the transcriber the
deployment routes the format to ([the
transcriber](../architecture/document-extraction.md#the-transcriber)), at most
`LOOM_KNOWLEDGE_STT_JOBS_IN_FLIGHT` calls at once across the deployment, checks the
transcript it answers, stores it and hands the job to the ingest queue, which converts it
as a `.transcript.json` upload and publishes it. The document's original is that
transcript (`<name>.transcript.json`, what `knowledge.download` serves), its metadata's
`transcribed_by` names the transcriber's backend and model and what the transcript lacks
(`speakers`, `word_times`, `word_confidence`, `visual` for a video), and a search hit's
`discussion.transcribed_by` says the same; only an audio or video document serves it,
whatever another document's metadata holds. What the transcript lacks is also its
coverage's `lost`, so such a job ends `partial` rather than `ready`, with `retrieval`
`ready`, whatever `allow_partial` says: the document is searchable all the same. Every
video ends `partial` (`visual`), as does a transcript whose transcriber labels no speakers,
or times or scores no words.
The media is not kept: once its job ends, the upload's bytes are left to the originals
sweep.

A job that may not run yet stays `pending`, with `error_code` saying why and
`next_attempt_at` when it is tried again; a wait spends no attempt:

| `error_code`            | Waits for                                                                                                    |
| ----------------------- | ------------------------------------------------------------------------------------------------------------ |
| `over_quota`            | the namespace's `LOOM_KNOWLEDGE_STT_DAILY_AUDIO_SECONDS` (a day of audio) over the last 24 hours, 0 for none |
| `over_budget`           | the namespace's `LOOM_KNOWLEDGE_STT_CAP_SHARE` (half) of its daily spend cap                                 |
| `extractor_busy`        | a free slot of the transcriber                                                                               |
| `extractor_unavailable` | the transcriber's capabilities, which could not be read                                                      |
| `quota_unread`          | the audio quota or the spend total, which could not be read                                                  |
| `optout_unreadable`     | the attribution opt-out list, which could not be read                                                        |

A job ends `failed` with `no_extractor` when no transcriber of the deployment takes the
format, `too_large` past `LOOM_KNOWLEDGE_STT_MAX_MEDIA_BYTES` (2 GiB; the upload is bound
first by `LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES`) or the transcriber's own `max_bytes`,
`too_long` past the lower of `LOOM_KNOWLEDGE_STT_MAX_MEDIA_SECONDS` (4 hours) and the
transcriber's own bound, which `knowledge.formats` answers as `max_media_seconds`,
`no_speech` when the media holds no speech, and `stt_unpriced` when the route is a remote
endpoint and `LOOM_KNOWLEDGE_STT_PRICE_PER_MINUTE_USD` is unset. `no_extractor` and a
`too_large` past the setting are known when the ingest runs, so its answer is already
`failed`. A job's end releases its upload, so `knowledge.ingest` refuses an upload a job
of which has ended (`409 PRECONDITION_FAILED`, as an expired upload): upload the file again
first. `knowledge.ingest_status` answers `media`, the media's length
in seconds and its transcriber, once transcribed. A cancel stops a running call within 15
seconds. Each call the transcriber answers writes one `worker.knowledge_transcribe` row to
`loom.agent_events` with its audio seconds, cost and outcome, which the quota and the spend
cap read; an answer with no speech or one that fails the transcript check is booked too,
and one Loom cannot read (out of the extractor contract, `invalid_artifact`, or past
`LOOM_DOCUMENT_EXTRACTOR_MAX_ARTIFACT_BYTES`, `resource_limit`) is booked at the length
bound, the most the call may have cost. A call that answers nothing (an error, a timeout,
a cut) books nothing, and a job makes at most `LOOM_KNOWLEDGE_INGEST_MAX_ATTEMPTS` calls.

The dashboard's **Add document** follows an audio or video file through its transcribe
stage: **Queued for transcription…**, then **Transcribing…**, read every 5 seconds while
the job is in its transcribe stage. A job that waits shows `Waiting (<error_code>): <message>`
and the local time of its next attempt, and the dialog goes on following it; a failed one
shows `Failed (<error_code>): <message>`, with the codes above. Both `ready` and `partial`
finish as success, "Added `<source>`: revision N, transcribed.", naming what the transcript
does not carry when it lacks something ("…, transcribed; not in the transcript: the video's
picture (audio only)."); among several files, the file's row is done. A file over the
upload cap is refused before it is sent; for audio or video the refusal adds that long
recordings are read from a [recording source](#a-recording-source), and for video that an
audio-only export is a fraction of the video's size. An erasure of the namespace or of the
uploader cuts a running call ([transcription
jobs](../architecture/document-extraction.md#transcription-jobs)).

For an audio or video file added on its own, not among several, **Add document** shows the
transcription options under **Transcription**: **Spoken language** (a tag such as `en` or
`pt-BR`, with common ones suggested; left empty, the transcriber detects it), **Speaker
labels** (**Transcriber default**, **Label speakers** or **No labels**) and **Words to
recognise** (names and terms, one per line, at most 100 of at most 64 characters each).
Anyone who may add the document sees them. The upload sends `transcription` with only the
options changed from these defaults, and none when all are untouched; a tag or a list the
server would refuse is said under its field before anything is sent. A server of the
earlier build during a [rolling upgrade](../architecture/rolling-upgrades.md) names
`transcription` in `ignored_args`, having queued the file without the options, so the
dialog cancels that job (`knowledge.ingest_cancel`) and says "Not applied by this server:
transcription options. The upload was cancelled; nothing was stored.", keeping the options
to send again. A job that published in the moment before the cancel stays listed, and the
line says instead that the file was already added without them.

### A source worker's originals

A source worker that holds a turn of its source puts a file as the source's copy instead
of the text it read, once the claim's `server_features` lists `originals` (every live
process runs a build that takes them). It uploads the bytes under the turn's claim:
`POST /v1/knowledge.upload?org=&namespace=&filename=&source=<name>` with the claim in the
`X-Loom-Source-Claim` header, never in the query. For the same reason `filename` names
only the format, `original.` and the file's extension (`original.pdf`, `original.mp3`,
`original.transcript.json`), and the file's own name goes in the put's `filename`; the
upload row keeps that neutral name whatever the query sends. The upload is refused
`409 CLAIM_LOST` unless the claim is the caller's current turn of that source,
`503 OVERLOADED` (reason `rollout_incomplete`, `Retry-After: 30`) before every live
process takes originals, `503 BACKEND_UNAVAILABLE` (`Retry-After: 5`) for a mirrored
source when the deployment's mirror latch, set before a mirror is written, cannot be set,
and `413` past `LOOM_KNOWLEDGE_SOURCE_WORKER_MAX_ORIGINAL_BYTES` (256 MiB by default).
The file is stored where the source's copies live, the namespace or a mirrored source's
mirror, and the answer names the request's namespace. A source worker's put in that same
place that names the upload's `upload_id` reads it, and the id is answered to the
uploader alone. The upload expires as any other.

`knowledge.source.worker.put` with `payload_kind` `original` names the file (`filename`,
`media_type`, `content_sha256`, `size_bytes`). Without an `upload_id` it asks whether the
bytes are needed: a copy read from the same bytes answers `unchanged` (at another revision
its row alone is written again), or `stored` when the put names a new title, or new tags
at another revision: its text is written again under them with no new extraction. A
transcription of the same bytes still open answers `queued`, one that ended failed or
cancelled and is not submitted again yet `extraction_failed` with its code (a code a
raised bound or the day's wait lets through is queued again), a format no extractor or
transcriber here reads `no_extractor`, else `upload_required`. A transcript file is read
whole in the put, so one larger than `LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES` answers
`too_large`, and while it is read and converted it holds the claim upload pool as an
upload of its size does (`claim_upload_bytes`). With the `upload_id` a document format is
extracted in the put and stored with the file as its original, an audio or video format is
queued for transcription and its transcript stored as the copy once it is ready (the
recording's `participants` fill the transcript's participant list and no labelled speaker
is tied to one), and an upload whose size or SHA-256 differs answers `object_mismatch`,
storing nothing. A document whose extraction failed leaves no job to remember the failure:
each listing that names it uploads and extracts it again, and counts it again, until the
file or its row is fixed. The put's `labels` and `derived_from_run` label the copy as a
text put's: the probe that asks for the bytes refuses a declaration the put would refuse,
and an audio or video file's copy is stored with the label computed when its put queued
the transcription. Its `links` and `facets` are kept with the copy as a text put's are,
and its answer counts what was left out the same way, once a document: only `stored`,
`unchanged`, `queued`, `over_cap` and `over_budget` count them. `over_cap` and
`over_budget` store no copy yet still count, and an original's `over_cap` is answered
before extraction. The probe's `upload_required` counts none, and the put that sends the
bytes counts them; an audio or video file's copy is derived when its transcript is
written, so its `queued` put counts only the declared values it left out. A source's open
transcriptions count toward its `max_documents`, so a put past the cap answers `over_cap`
before anything is transcribed. `payload_kind` `transcript` carries Loom's transcript
JSON ([transcript uploads](#transcript-uploads)) in `payload`. A transcript's copy goes
through the namespace's speaker suppression and attribution opt-out as a source's meeting
does, and keeps no original
([source worker boundary](../architecture/mcp-source-worker-boundary.md#the-sync-worker)).
The transcription job of an audio or video original holds the copy's title, tags and
metadata, its access list with the readers' email addresses, and the recording's
participants, their names and emails, in its own row, written as the sync worker
(`user_id` `-`): erasing one user's data does not reach them. The row lasts until the
job's 30-day expiry or the namespace's erasure.

### Many files from the dashboard

An empty collection the person writes also accepts files and folders in its **Drop files
or folders here** area. Dropping opens the same **Add document** preview for that
collection; the person confirms before any upload starts. A folder keeps its nesting as
[below](#a-folder-from-the-dashboard).

The Documents page's **Add document** takes several files at once, picked together or dropped
on it, and names the place they go to. Each file is its own upload and ingest, as above,
under its file name as the source; there is no batch op. Before sending, the dialog
leaves out and lists hidden files, files an operating system or an editor leaves
(`Thumbs.db`, `desktop.ini`, `~$` lock files) and files whose name and type match no
format `knowledge.formats` lists. One upload sends at most 200 files and 1 GB, counted
over the files it sends; the rest wait in the dialog, and **Upload the next files** sends
them.

At most three of a batch's jobs are open at a time, each followed to its end: the ingest
worker takes one job per namespace in turn, so a batch that queued everything at once
would hold up every agent writing there. The dialog stays open while files are sent. A
step the server answers with `retryable: true` (a rate limit among them) is sent again
after the wait it asks for, for at most a minute; a file that fails otherwise fails
alone, and **Retry failed** sends the failed ones again. **Stop** sends no more, not
even a file waiting out a rate limit, and asks the open jobs to stop
(`knowledge.ingest_cancel`); one already publishing may still be added. A file whose
text a [required regression suite](regression-suites.md#a-document) holds is listed as
**Held by a suite** with the server's sentence, which names the hash to record results
for, and is counted apart from the failed ones; it is not sent again by **Retry
failed**.

A file whose source is new is ingested with `expected_revision: 0`, so a second job for
it publishes nothing. For files whose source is already there, the person picks: replace
them, each becoming its document's next revision and keeping its title, description and
tags, or skip them (picked first when most of the files to send are already there). The
check reads the place's first 10,000 documents; past them, a file whose source exists is
skipped.

### A folder from the dashboard

A folder picked or dropped on **Add document** keeps its shape: the folder and each folder
inside it become [collections](../architecture/sharing.md), nested as the folders are,
inside the collection shown, and each file goes into its folder's collection as its own
document. Folders are taken once the Documents page has listed every collection the person can
read, and not while it holds too many to list.

- **Preview.** Before sending, the dialog lists the collections it will make and the ones
  the list says are there already.
- **Refusals.** It refuses folders nested deeper than collections may (at most eight
  collections above any folder's collection, the collection shown and the ones above it
  that the person can read included; a deeper tree past one they cannot read is refused
  when its collection is made), folder names that cannot be collection titles (over 200
  characters, an invisible character, or only spaces), and more than 100 collections its
  preview lists as new in one pick of folders.
- **Made by title, before the files.** A collection is made by its title
  (`collection.create` with `derive_name`), so a folder sent again reuses its collections.
  An upload makes the collections of its folders first, then sends their files: files held
  past one upload's limits, or a **Stop** while the collections are made, make none. A
  folder whose collection cannot be made fails its files with the reason, and the others go
  on.
- **My files and namespaces.** These hold no collections, so the person picks: make each
  dropped folder a top-level collection, its folders inside it (one of the person's own
  with that title is reused; a top-level collection belongs to the org, and only the members
  added read it), or add the files there with their folder paths as their sources.
- **Files already there.** Before the upload, the dialog reads the collections it expects
  the folders to reuse and offers to replace or skip the files found there. Once a
  folder's collection is made, what it holds decides: the person's choice applies to the
  files found in the collection the server answered with, which may not be the one
  expected (at the top level the server reuses only the person's own). A file found in a
  collection the check did not read for it is skipped, since no one was asked about it,
  unless the person picked Replace or Skip, which then applies. Two folders the server
  answers with one collection send a file of a name once.
- **Reading.** At most 2,000 files are read from the folders. Hidden folders are not read
  and are listed (a picked one with how many files it holds), and a browser does not read
  an empty folder. Sibling folders whose names differ only in case or spacing become one
  collection; a file whose path then repeats is skipped and listed.

[Moving documents](#moving-documents) puts one in another collection later.

## Datasets

An ingested CSV, XLSX or Parquet file's tables are also typed **datasets**: each sheet (a
CSV or Parquet file's one table) with a schema and its rows as typed values, published
with the revision that holds them. `knowledge.dataset_get` (viewer) returns the live
revision's datasets of a source (`dataset_id` for one): each with its `columns` (`name`,
the `type` its values are held as, what the extractor `inferred`, and `stored`), its
`schema_state`, the `clarifications` it needs, `row_count`, `rejected_rows` with the first
of them and why, `complete` (false unless the extraction kept every value of the table:
[datasets](../architecture/document-extraction.md#datasets)), the `snapshot_id` serving it
and, with `sample_rows` (up to 50), its first rows: those of the first 20 datasets of the
source, so a workbook of more sheets reads the others by `dataset_id`.

| `schema_state`        | Means                                                               |
| --------------------- | ------------------------------------------------------------------- |
| `inferred`            | every column took the extractor's type and nothing needs an answer  |
| `needs_clarification` | a column or the header needs an answer (below) before it is trusted |
| `approved`            | a writer approved the schema with `knowledge.dataset_approve`       |

| Clarification      | Means                                                                                                                  |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| `mixed_types`      | the column holds values of more than one type; it is held as text                                                      |
| `generated_name`   | the header cell is empty, so the column is named `column N`                                                            |
| `duplicate_name`   | the header repeats a name, so the column is named `<name> (2)`, `(3)`, ...                                             |
| `header_like_data` | every column name reads as a number or a date: the first row may be data (not when `header_rows` is 0, as for Parquet) |
| `past_capacity`    | every slot of a type is taken, so the columns of it past them are not stored                                           |

A column's type is `string`, `number`, `bool`, `date`, `datetime`, `time` or `duration`
(in seconds). A row with a cell error (`#DIV/0!`) or a value its column's type cannot hold
is rejected and counted, never stored half typed. A dataset holds up to 24 text or time,
32 number or duration, 8 date or date-time and 8 boolean columns. The first 24 number or
duration columns hold a value to nine decimal places (a value with more is rounded there),
the rest a double.

`knowledge.dataset_approve` (writer, audited) approves a dataset's schema. It names the
`snapshot_id` the caller reviewed (`409 PRECONDITION_FAILED` once another serves) and, in
`columns`, the types to change (`{"amount": "number"}`); a retype types the rows again
from the stored extraction under a new snapshot, rejecting the values that do not fit, and
answers `retyped: true`. An approval answers every clarification but `past_capacity`. The
next revision of the source keeps the approval when its columns are the same names in the
same order, and is inferred again otherwise. A text write over the source, or
`knowledge.delete`, stops serving its datasets; `knowledge.update_metadata` keeps them
([datasets](../architecture/document-extraction.md#datasets)). A metadata edit takes
the source's claim, so it waits while an ingest's publish or an approval of the source
holds it, answers 503 `OVERLOADED` (`reason: "source_busy"`) after 10 seconds of that,
and edits the document as it reads it under the claim.

`knowledge.query` (viewer) calculates over datasets with a typed plan, no model involved:
up to four datasets of the namespace (`source_uri`, `dataset_id`, an `alias`), filters
(`where`: `eq`, `ne`, `lt` to `ge`, `in`, `not_in`, `is_null`, `not_null`, `contains`,
`starts_with`), an inner join of each dataset past the first to an earlier one (`joins`),
groups (`group_by`, a date or date-time by `day`, `month` or `year`, in UTC) and
aggregates (`count`, `count_distinct`, `sum`, `avg`, `min`, `max`), or the rows themselves
(`select`, each with its `row_ids`). A facets dataset reads the items' facet values instead
([facet aggregates](#facet-aggregates)). Every row of the live snapshots is read, never a
sample; a decimal's sum and average keep every digit a dataset holds (an average rounded
to nine places; a dataset's number columns past its first 24 number or duration columns
are doubles), and a sum of no values is null. A plan that needs more rows, time or memory
than one request may use fails with `422` rather than returning part of a total. The
response carries a `receipt` naming each snapshot read (`snapshot_id`, `revision`,
`row_count`, `rejected_rows`), the plan, the statement and its parameters; `complete` is
false, with `incomplete` saying why, when a dataset left rows out. A dataset that needs
clarification answers `422` until it is approved, and one replaced (by an ingest or a
retyping approval) while the query ran answers `409 PRECONDITION_FAILED`: run it again
([queries](../architecture/document-extraction.md#queries)).

## Where originals are stored

An original's catalog row in `loom.document_blobs` says where its bytes are. With
`LOOM_DOCUMENT_OBJECT_STORE=clickhouse` (the default) they are the row's `data`. With `s3`
(which needs boto3, the `aws` extra the Docker image installs) each upload is written as its
own object, `<LOOM_DOCUMENT_S3_PREFIX>/<org>/<namespace>/<sha256>/<write id>`, in
`LOOM_DOCUMENT_S3_BUCKET` of an S3-compatible store (`LOOM_DOCUMENT_S3_ENDPOINT_URL`,
`LOOM_DOCUMENT_S3_REGION`; credentials from the AWS credential chain), with the store's
SHA-256 check, before the row naming it is written. The org and namespace segments of a
key are percent-encoded. A row is read from wherever it says, so originals stored before
a switch keep downloading. A download over 4 MB streams from the bucket; an object
missing from the bucket answers `410 BLOB_GONE` and a bucket that fails answers
`503 BACKEND_UNAVAILABLE`, never an empty file. Each process runs at most 8 bucket
transfers (uploads, and downloads up to 4 MB) and 4 bucket streams at once; one more
waits up to `LOOM_CH_POOL_WAIT_MS` and then answers `503 OVERLOADED`.

`loom knowledge migrate-originals` moves the originals still held in ClickHouse to the
bucket (`--org`, and `--namespace` with it, narrow it; `--dry-run` counts them and their
bytes, and exits 1 when it lists a namespace a run would refuse). It refuses to move
anything unless `LOOM_DOCUMENT_OBJECT_STORE=s3` (a dry run, which only reads ClickHouse,
sizes the move before that); set that on every replica first, so no new original lands in
ClickHouse behind it, and only once every replica runs a build that reads bucket rows. It
walks one namespace at a time in key order, and moves only the originals the namespace
needs now: those a live document names, or an unexpired upload or an open ingestion holds.
The rest are counted as left to the `document_blob_gc` sweep, which deletes each once it
is older than `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`; one that is needed again by then moves
on a later run. For each original it checks the row's bytes against their size and sha256,
writes them to a new object with the store's SHA-256 check, reads the object back and
hashes it, and then writes the catalog row naming the object. That row switches every
document with those bytes at once. Its version is one millisecond after the row it
replaces, not the time it lands, so a write of the same bytes after the walk read the
original outranks it however the rows merge, and a moved original keeps its age for the
sweep. The ClickHouse copy stays until `loom.document_blobs` merges the two rows;
`OPTIMIZE TABLE loom.document_blobs FINAL` drops it at once. From then on a ClickHouse
backup holds no bytes of the moved originals: back the bucket up on its own ([backup and
recovery](../operations/backup-and-recovery.md)).

A move is fenced by the erasure ledger. An erasure covers an original when it is its
namespace's or any user's of the org: a user's erasure finds that user's originals through
their upload records and documents, which any write can add to, so the move does not guess
whose an original is. A namespace is not started while the ledger holds a covering erasure
that is unfinished or finished within the last minute, and an erasure registered later
ends each move it catches after that move's copy (below); run the command again once it
has finished. A failed erasure counts as unfinished: the erasure recovery worker retries
it, and one past its attempts finishes through `loom erasure-re-verify --resume`.

One registered while the object was written ends the move before its row, and the move
deletes its own object, which no row names. While the original is still held in ClickHouse
after that (the erasure has not reached it yet, or a user's erasure kept it for another
writer), it is reported, to move on a later run if it is still there. One registered as
the row lands may have deleted the original first. A namespace's erasure deletes every
original of its namespace, so the move deletes its row and object at once. A user's
erasure deletes every object of an original it takes, so the move waits for it to finish
and deletes its row when its object is gone; when the object is still there and its row
too, the erasure kept the original and the switch stands (unless a later write outranks
it, as below), and when only the row went (a replica without the bucket set deletes rows
only), the move deletes the object. The fence counts on every replica running with
`LOOM_DOCUMENT_OBJECT_STORE=s3`: a replica without the bucket that runs a user's erasure
may keep a moved row it did not see, and no check can tell that from an erasure that kept
the original. One that has not finished after 600 seconds (a failed one is waited for
too), or a check that fails after the switch, is named, and the switched row is left to
it.

The row is written only within the time an upload has to write its object, counted from
the write as an upload's is and well inside `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`, after
which the bucket walk may take an object no row names; a copy that takes longer deletes
its object and is reported. An original nothing needs any more by the time its row lands
(its last document went meanwhile) keeps its switched row, which the sweep deletes once it
is old enough (counted from its last upload, not the move), as any original nothing names.
When the move's last read of the row finds none (the sweep took the original, row and all,
as it landed), the move deletes its object at once; a sweep delete landing after that read
leaves the object to the bucket walk.

An original whose bytes do not hash to their sha256 or fill their size, one an erasure
held back, one whose object key would be too long, or one the bucket refused or was too
slow for is reported and stays where it was. The command exits 1 for those, and for a
switched original it could not confirm. An original uploaded again or deleted while the
command ran keeps what that write left, and the move deletes the object it wrote (or, when
the write landed after the move's last read of the row, leaves it to the bucket walk once
the rows merge). An object a crash leaves is the sweep's, as an upload's is. The command
is idempotent: run it again after a stop or a failure.

The server's credentials need `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` and
`s3:ListBucket` on the bucket and prefix, and under the Postgres authority on
`<document_s3_prefix>-offloads/` and `<document_s3_prefix>-scip/` too, where context
offloads ([storage layout](../architecture/storage-layout.md#context-offloads)) and
compiler-tier upload parts ([backup and
recovery](../operations/backup-and-recovery.md#compiler-tier-upload-parts)) keep their
bytes. With the governance journal on the bucket, they need `s3:PutObject`,
`s3:PutObjectRetention`, `s3:GetObject`, `s3:DeleteObject`, `s3:DeleteObjectVersion`,
`s3:ListBucket` and `s3:ListBucketVersions` on `<document_s3_prefix>-governance-journal/`
too ([backup and recovery](../operations/backup-and-recovery.md#governance-journal-store)).
Without `s3:ListBucket`, S3 answers a read of a missing object with `403 AccessDenied`
instead of `404 NoSuchKey`, so a gone original answers `503` rather than `410`, and the
sweep's walk and every erasure of the bucket fail. A namespace erasure also reads the
bucket's versioning and, for a versioned bucket, its lifecycle and its object versions
under the erased namespaces, so it needs `s3:GetBucketVersioning`,
`s3:GetLifecycleConfiguration` and `s3:ListBucketVersions`; without them it fails, and the
recovery pass retries it ([the receipt](memory/retention-and-erasure.md#the-receipt)).

The `document_blob_gc` sweep, with a bucket:

- deletes an unreferenced original's objects with its rows, and the record of who uploaded
  it only once they are gone (when the bucket refuses, the walk drops the record with the
  last object);
- keeps a row naming an object outside the configured bucket, and records it as the
  pass's failure. A pass reads a namespace from its first original, so after a bucket
  change that leaves 20,000 or more such rows first in a namespace, the rest of that
  namespace waits until the rows are fixed;
- walks the bucket, `LOOM_DOCUMENT_BLOB_GC_OBJECT_PAGES` (20) pages of 1,000 keys per
  pass from where the last pass stopped, and deletes an object no row names (one a
  re-upload replaced, once the replaced row is merged away, a write whose row never
  landed, one a failed delete kept) once it is older than
  `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`. One walk takes one pass per 20,000 keys (at the
  hourly default, a day per 480,000 objects).

The bucket and prefix are this deployment's alone: two deployments whose roots (the prefix,
under the Postgres authority the `-scip` and `-offloads` roots beside it, and the governance
journal's `-governance-journal` root) overlap can delete one another's objects. Erasure
does not wait for the walk: it deletes the scope's objects before their rows, and a user's
erasure keeps another user's write of the same bytes, which that user's upload record
locates ([retention and erasure](./memory/retention-and-erasure.md)).

Switch to `s3` only when every replica runs a build that reads the row's location: an
older build reads the empty `data` column and answers the download `410 BLOB_GONE`. For
the same reason, do not roll back past this build while rows name objects: an older
build's erasure deletes those rows and cannot reach their objects, and its sweep never
walks the bucket. Keep the bucket and prefix fixed while any row names an object under
them; an erasure that finds a row naming an object elsewhere fails rather than leave the
bytes. The bucket needs its own backup, and a versioned bucket keeps erased originals until
a lifecycle rule expires their noncurrent versions ([backup and recovery](../operations/backup-and-recovery.md)).

Under the Postgres authority the catalog row is a Postgres row (`loom.document_catalog`),
and so is each upload record (`loom.document_uploaders`); the first boot copies both from
ClickHouse once. `loom.document_blobs` then holds only the bytes of the originals kept in
ClickHouse, and the copied rows, which no request reads. A write stores the bytes, then
writes the catalog row. A move's switch changes the catalog row only while it still holds
the version the walk read, so a write of the same bytes after that read keeps its row,
and the move then deletes its object. The switch writes ClickHouse nothing: the sweep
frees the bytes row once no catalog row holds the original's bytes there and it is older
than `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`, walking `loom.document_blobs` a page at a time
from where its last pass stopped and sparing a namespace with an active legal hold. The
sweep's walk of a namespace reads catalog rows a page at a time, less the originals
ClickHouse still names, at most 25 pages a pass, and the next pass goes on from where it
stopped; so does its walk across namespaces, when a pass ends at its deadline. After a
Postgres restore, `loom reconcile` relinks the catalog rows whose bytes the sweep freed to
their moved objects ([backup and recovery](../operations/backup-and-recovery.md)).

## Getting files in: the ingest CLI

For a one-off push of a local file, an `s3://` object or an `https://` page,
`dev/loom_ingest.py` uploads the bytes as they are and ingests them
([ingesting files](#ingesting-files)), so the server's extractor parses them (the server
converts a [transcript upload](#transcript-uploads)) and the CLI parses nothing. A folder
registered as a [document source](#document-sources) is pulled by the server instead.

```bash
make ingest FILE=docs/runbook.md TAGS=ops,runbooks      # wraps dev/loom_ingest.py
python dev/loom_ingest.py --namespace project-x --title "Q3 spec" spec.pdf
python dev/loom_ingest.py --source-uri 'github://acme/spec.md' spec.md
python dev/loom_ingest.py --no-wait --allow-partial scans.pdf   # print the job id and return
python dev/loom_ingest.py s3://acme-docs/runbooks/      # every object under the prefix
python dev/loom_ingest.py https://example.com/page.html --dry-run
```

| Source                                     | Handling                                                                                                             |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------- |
| A local path                               | Uploaded under its file name, which names the format.                                                                |
| `s3://bucket/key` or `s3://bucket/prefix/` | One object, or one ingest per object under the prefix (boto3 credential chain, the `ingest` extra).                  |
| `https://…`                                | Fetched with a 30 s timeout and a 10 MB cap; a path with no extension names the format by the response's media type. |

It reads the token from `--token`, `LOOM_API_KEY`, `~/.loom/config.json` or `~/.loom/token`, the
server from `--base-url` or `LOOM_BASE_URL`, and defaults `--namespace` to the token's default
namespace, `--title` to the file name less its extension (for a `.transcript.json` file, to the
file's own `title`, else its name) and `--source-uri` to `file://<absolute path>`.
Each ingest publishes the source's next revision. The CLI waits for each job (`--timeout`,
600 seconds) and prints its revision, chunks, format and warnings, or its `error_code`
when it failed; `--no-wait` prints the job's id instead. `--format` names a format the file
name does not, `--allow-partial` publishes an extraction that lost part of the file, and
`--dry-run` prints what it would upload. A format no configured extractor serves fails
`format_unavailable`. `loom demo` ingests `AGENTS.md` and asks a question of it, which is
the shortest check that the knowledge plane works on a fresh stack.

## Example

Store a runbook, find a passage and read its section (Python SDK, stock stack):

```python
from loom import Agent

async with Agent("dev", "local", "docs-bot", base_url="http://localhost:7777") as agent:
    await agent.knowledge.add(
        open("runbook.md").read(),
        source_uri="file:///srv/runbook.md",
        title="Ops runbook",
        tags=["ops"],
    )
    hits = await agent.knowledge.search("how do I roll back a deploy", top_k=3)
    for h in hits:
        print(h.source_uri, h.section, round(h.similarity, 3))
    outline = await agent.knowledge.outline("file:///srv/runbook.md")
```

The same search over HTTP:

```bash
curl -s localhost:7777/v1/knowledge.search -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"org":"dev","namespace":"local","query":"roll back a deploy","namespace_scope":"this","narrow_spans":true}'
```

## Knowledge gaps

A knowledge gap is a question several users keep asking in a namespace that no memory or
document answers. `knowledge.gaps.list` (admin) lists them, most askers first, and the
dashboard's Documents page shows them to the namespace's admins as **Unanswered questions**.

Needs `LOOM_KNOWLEDGE_GAPS_ENABLED=true` and capture on for the namespace: its
`capture_generation_io` set to true, or `LOOM_LANGFUSE_CAPTURE_IO_LEVEL` set to `query` or
`all` for a namespace that has not chosen
([recording misses](../architecture/knowledge-gaps.md#recording-misses)).

A search counts as a miss when the op the caller invoked found nothing to use: a
`memory.search` that abstained or answered at high retrieval risk, a `knowledge.search`
with no close or exact-key hit, or a `loom_search` whose memory section missed as
`memory.search` does, or had every hit fall below its precision floor, and whose other
sections came back empty. A memory or `loom_search` miss counts only when the search read
the namespace-wide rows, with no filter that narrows it to part of the namespace, from a
token that reads the whole namespace
([knowledge gaps](../architecture/knowledge-gaps.md#recording-misses)). A later page or a
degraded answer is not a miss. The asker is the person the token stands for (its end user,
else the person who created it), never a body field, and each miss is kept 16 days; a pass
groups the last 7. Once a day the `knowledge_gaps` worker groups a namespace's misses by
their normalised text, drops every query fewer than `LOOM_KNOWLEDGE_GAPS_MIN_ASKERS`
askers asked in that form, and merges the alike ones.

With auth on, a `knowledge.search` or `loom_search` over a namespace with an active source
whose access follows the store's permissions records no miss, so gaps there form from
`memory.search`.

```bash
curl -s localhost:7777/v1/knowledge.gaps.list -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' -d '{"org":"dev","namespace":"local"}'
```

How misses are recorded and grouped, their erasure and their rolling-upgrade notes are in
[knowledge gaps](../architecture/knowledge-gaps.md).

## Knowledge reports

An agent or client that finds a memory claim or a document wrong or outdated, or finds
knowledge missing, files a report with `knowledge.reports.submit`. A report never edits
its target. The namespace's admins read the queue with `knowledge.reports.list`, open a
report with `knowledge.reports.get`, and take, resolve with the revision that fixed the
target, or dismiss it with `knowledge.reports.update`. A report with no target, about
missing knowledge, is resolved by naming the memory or document that now holds it
(`resolution_kind`, `resolution_key` and, for a memory row, `resolution_agent`), and the
server stores the revision it read there. A reporter lists the reports they
filed with the same `knowledge.reports.list`, which serves anyone below admin their own
reports alone, and adds evidence to their own report with `knowledge.reports.evidence`.

From a terminal, `loom reports list --namespace <ns>` prints the queue (`--state` and
`--kind` repeat, `--mine` lists the reports assigned to the caller and `--filed-by-me`
the ones the caller filed), `loom reports show <report_id> --namespace <ns>` prints one
report, and `loom reports take`, `release`, `ask-evidence`, `resolve`, `dismiss` and
`reopen`, each with the report's id and `--namespace <ns>`, write at once with the
version they read; `ask-evidence`, `dismiss` and `reopen` need `--reason`.
`loom reports evidence <report_id> --namespace <ns> --run <run_id>` adds a reference, and
`loom reports file` files a report.

A person who labels an assistant answer `wrong` files one open `incorrect` report on each
memory and document the answer cited that its reads verified and that still holds the
cited version, in the namespace that holds it. The server files these under its own actor
`process:answer-feedback` with the person as reporter, so they list as the person's
reports, and the problem text names the answer's run
([answer feedback](../architecture/assistant.md#review-drafts-and-answer-reports)).

`knowledge.reports.list` with `group_by: ["target"]` answers the revisions the reports
are about in place of the reports: one row for each revision of a memory row or a
document copy, with how many reports, distinct reporters and distinct runs name it and
when it was last reported, the one reported last first. The filters of the list apply,
and `target_version` beside `target_key` keeps the reports about one revision
([reading reports](../architecture/knowledge-reports.md#reading-reports)).

A report with no target can also name the search that found nothing usable, in `search`:
the `X-Request-Id` of the search's response, its op, the verdict the answer carried
(`abstain_code`, `term_leg`, `retrieval_risk`, `degraded`) and up to 20 of the hits it
served. It holds no query. The server stores it as the caller's account and confirms
none of it: `knowledge.reports.get` serves it with `client_reported: true`, and marks a
hit `recorded` when the read record held it under that request id as the report was
filed. The reporter reads every hit they sent; an admin reads the hits the report's
namespace itself holds
([the search a report names](../architecture/knowledge-reports.md#the-search-a-report-names)).

Deleting a report's target deletes no report: the target then reads as gone, the reporter
still reads their own words, and a maintainer's reason is shown to nobody while the target
cannot be read.

A person reports a problem from the dashboard with **Report a problem…**: in a memory's
**More** menu, in a document's preview on the Documents page, on each hit of its
**Find a passage**, on each memory and
document row of a run's [read list](runs.md#what-a-run-read), and on each definition of a
name that differs on the Review queue's Definitions tab. The dialog asks whether the
item is incorrect or out of date, what is wrong and, optionally, what it should say. It
files the report in the namespace that holds the item, about the revision on screen, and
changes nothing else. It then says whether the report was filed, was already filed and is
taken or waits for evidence, or was not filed because a report in the same words is
closed, and links to the report. It takes the writer role on the namespace that holds the
item ([how the dashboard files a report](../architecture/knowledge-reports.md#dashboard)).

A search on the dashboard's Recall page that abstained or found nothing offers **Report
missing knowledge…**, unless your private notes are its only rows. The button files a report
with no target that names the search. An answered search of the Documents page's **Find a
passage** offers it too.

In the dashboard, the Review queue's [Reports tab](dashboard.md#the-review-queue) opens a
report with the acts its state allows. An admin takes or releases it, asks its reporter
for evidence, dismisses or reopens it, each of the three with a reason, and links a
related report by its id; a link is added to the report's links and merges nothing. The
person who filed a report adds a run's id as evidence while the report is open, taken or
waiting for evidence; on a report that waits for it, that
sends the report back to the admin who took it, or to the queue. An admin resolves a
report from the same dialog: for a report about a memory or a document the dashboard
reads the item and sends the revision readers are served now, and for a report with no
target it takes the memory or document that now holds the knowledge.

```bash
curl -s localhost:7777/v1/knowledge.reports.submit -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"org":"dev","namespace":"local","agent":"cli","kind":"outdated","target_kind":"memory","target_key":"pricing/plan","problem":"The plan price changed."}'
```

The reporter, the read checks, the states and their erasure are in
[knowledge reports](../architecture/knowledge-reports.md). A host that investigates
reports, facts or documents records the investigation as a
[correction](../architecture/corrections.md) with `knowledge.corrections.open`.

### Asking to remove a meeting, a thread, a page or your words

A person who reads a meeting transcript, a chat, issue, change request or email thread,
a page whose turn map names who wrote its blocks, or a decision mined from a meeting or a
chat asks the namespace's admins to remove it with `knowledge.reports.request_removal`,
which takes the viewer role: `remove_what` `item` keeps the meeting, thread or page out of
Loom, and `my_words` removes the requester's words from it. Those are the documents a
person erasure acts on. The target is the item's address, a Slack or Drive link to it, or
a decision's memory id, read as the caller reads it; one they cannot read answers as not
found. The request is a report of kind `remove`, and it reaches the admins with the
requester's name and verified email. Asking again returns the same request, and a
declined one opens again with the new note.

An admin resolves it with what was done, sent as `resolution_action` on
`knowledge.reports.update`: `excluded`, `deleted_for_good`, `rule_added` (with the rule's
id) or `speaker_erasure` (with the erasure's id), or declines it with a reason the
requester reads. A request reads `taken` until what was done has finished: the item is
removed, or the erasure completes with nothing waiting on a legal hold. A speaker erasure
started with `report_id` takes the request until it finishes. The requester reads what
was done in **Reports you filed** and with `loom reports show`, and never reads why it
waits; the line of a request a speaker erasure resolved ends with what happens to the
copies a legal hold keeps
([removal requests](../architecture/knowledge-reports.md#removal-requests)).

From a terminal, `loom reports request-removal --namespace <ns> --document <address or
link> --remove my_words` files a request (`--memory-id` for a decision, `--note` for the
admins), `loom reports resolve <id> --namespace <ns> --removal rule_added --removal-ref
r_12` records what was done, `loom reports dismiss <id> --namespace <ns> --reason ...` on
a removal request declines it, and `loom erasure speaker erase --report <id>` starts a
speaker erasure that answers one. In the dashboard, **Ask to remove…** sits in the
Documents page's preview of the namespace's own copy of a meeting, a thread or a page, in the row menu
of a transcript of one of the namespace's recording sources and of a Slack thread, and in
a decision's **More** menu.

## Settings

| Setting                                                                                                                                                                                             | Effect                                                                                                                                                                                                                                                                                                                                  |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_KNOWLEDGE_WINDOW_TOKENS_<CLASS>`, `LOOM_KNOWLEDGE_WINDOW_STRIDE_SHARE`                                                                                                                        | How documents are split: the embedder's tokens in one window of each content class and the share of a window between window starts ([Chunking](../architecture/chunking.md), [Knowledge → Chunking](../reference/configuration.md#chunking)). `loom rechunk` [re-chunks](#re-chunking-stored-documents) stored documents after changes. |
| `LOOM_KNOWLEDGE_SEARCH_FANOUT_KINDS`                                                                                                                                                                | Which namespace kinds an `all_mine` search spans ([Knowledge → Search](../reference/configuration.md#search)).                                                                                                                                                                                                                          |
| `LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES`                                                                                                                                                              | How many of the caller's namespaces an `all_mine` search reads besides the addressed one ([Knowledge → Search](../reference/configuration.md#search)).                                                                                                                                                                                  |
| `LOOM_KNOWLEDGE_NOISE_FILTER`                                                                                                                                                                       | Whether [noise sections](#searching) rank below the hits close to the query and stay out of `context.pack` and `memory.stack` ([Knowledge](../reference/configuration.md#knowledge)).                                                                                                                                                   |
| `LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY`                                                                                                                                                     | The floor for knowledge hits in `loom_search` ([Mcp](../reference/configuration.md#mcp)).                                                                                                                                                                                                                                               |
| `LOOM_MEMORY_ASK_KNOWLEDGE_TOP_K`, `LOOM_MEMORY_ASK_SYNTHESIZE_ROUTE_MAX_DOCS`                                                                                                                      | Whether and how `memory.ask` reads knowledge ([MemoryAsk](../reference/configuration.md#memoryask)).                                                                                                                                                                                                                                    |
| `LOOM_KNOWLEDGE_SOURCES_MAX_PER_NAMESPACE`, `LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S`                                                                                                                 | How many document sources one repository namespace may register, and how long a source's probe may take ([Knowledge](../reference/configuration.md#knowledge)).                                                                                                                                                                         |
| `LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED`, `…_INTERVAL_SECONDS`, `…_IDLE_INTERVAL_SECONDS`, `…_MAX_PASS_SECONDS`, `…_DOCUMENTS_PER_TURN`, `…_CONCURRENCY`, `…_FULL_INTERVAL_SECONDS`, `…_MAX_FILE_BYTES` | Whether and how often the sync worker pulls sources, how long it sleeps when there are none, how long one pass may run, how many documents a turn handles, how many turns a process runs at once, how often a source is listed whole and the largest file it ingests ([Knowledge](../reference/configuration.md#knowledge)).            |
| `LOOM_KNOWLEDGE_GAPS_*`                                                                                                                                                                             | Knowledge gaps: whether misses are recorded, the asker threshold and the daily grouping ([Knowledge](../reference/configuration.md#knowledge)).                                                                                                                                                                                         |
| `LOOM_RETENTION_CHUNKS_DAYS`, `LOOM_RETENTION_DOCUMENTS_DAYS`                                                                                                                                       | Opt-in table TTLs; 0 keeps rows forever ([Retention](../reference/configuration.md#retention)).                                                                                                                                                                                                                                         |
| `LOOM_KNOWLEDGE_RETIRED_VERSION_PURGE_SECONDS`, `LOOM_KNOWLEDGE_RETIRED_PURGE_BEHIND_INTERVAL_SECONDS`                                                                                              | How long a replaced version of a document of class `imported` is kept, and how soon the next purge pass follows one that stopped at a bound ([above](#how-long-a-replaced-version-is-kept)).                                                                                                                                            |

## Limits

- **Embedding happens on the write.** `knowledge.add` embeds its chunks before it
  returns, in one batched provider call, so a slow provider makes the add slow. A chunk
  whose embedding input a live chunk at the document's own address holds under the same
  model keeps that vector and is not sent, as does one a live chunk elsewhere in the
  namespace holds when at most 16 chunks are still missing and the namespace is small
  enough for that read. So a re-send, an edit or a re-chunk pays only for its new or
  changed text, while a document of more than 16 chunks written at a new address embeds
  them all ([vector cost](../architecture/failure-and-recovery.md#vector-cost)). The
  model's name is the key: point `LOOM_EMBEDDING_MODEL` at a new name when the model
  behind it changes.
- **Search reads only the live embedding model's vectors.** After changing
  `LOOM_EMBEDDING_MODEL`, documents are invisible to vector search until re-embedded:
  `loom rechunk --apply` re-chunks and re-embeds them
  ([re-chunking](#re-chunking-stored-documents)), and skips a file `knowledge.ingest`
  stored from an upload, which only a new `knowledge.ingest` of its original embeds again.
- **A namespace with no chunk has no lexical leg**; its results are vector-only. The
  leg appears at the first search after the first upload. The statistics it ranks with
  (a namespace's chunk count and mean chunk length, and each term's document frequency)
  are cached in each server process for `LOOM_KNOWLEDGE_BM25_CORPUS_TTL_S` seconds, so
  while a namespace is changing each of those numbers can be that old
  ([lexical statistics](../architecture/clickhouse.md#text-indexes-and-lexical-search)).
- **Search time grows with the namespace.** The vector leg scans every live chunk of the
  namespaces a search reads. The lexical leg reads the stored counts of the query's
  words in a namespace whose postings are complete, one row for each chunk that holds
  one of them, so a word most chunks hold costs the most; in any other namespace it
  reads the words of every live chunk, stored at insert for a chunk of Chinese, Japanese
  or Thai text and split from the context and text of any other. Neither ranking reads a
  vector or a stored text: both are read at the keys of the page's rows
  ([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)).
  A search inside the sources named by `uri_prefix` scans only their chunks in the
  vector leg. In a synthetic run on an 8-core host, one namespace of 300,000 chunks did
  not sustain lexical or hybrid search at one search a second
  ([documents at scale](../benchmarks/results.md#documents-at-scale)). The run names two
  causes beside the size. The lexical statement it measured read the text and the full
  vector of every chunk a query word matched, which the ranking does not read. Under
  load its searches were refused by the session-protection check each one runs, not by
  the vector statement.
- **A Latin word written against Chinese or Japanese text with no space**
  (`使用ClickHouse`) is found by the lexical leg in a namespace whose postings are
  complete, with `match: "any"`. A query that holds the word alone misses it where a
  statement looks the word up in the text indexes, which hold the whole run: the lexical
  leg of a namespace ranked from chunk text, `match: "all"` in every mode, and
  `order: "recent"`. So with `match: "all"`, `query: "ClickHouse"` keeps no chunk
  `使用ClickHouse存储数据` and `query: "使用ClickHouse存储"` keeps it, since each word of
  that run is looked up among the chunk's words. A Korean noun is found with its
  particle (`서울에서`), not without it. Chunks stored before migration 460 hold each run
  of such text as one word in their postings and document frequencies until the steps of
  [upgrades](../operations/upgrades.md#keyword-search-in-chinese-japanese-and-thai)
  rebuild them.
- **A write at a `source_uri` replaces the document there.** An `add`, an `upsert` and
  each `bulk_add` entry retire the earlier version's text under both storage
  authorities. `replace: true` on `bulk_add` also skips an entry its live document
  already matches ([reload a corpus](#reloading-a-corpus)). A batch names each
  `source_uri` at most once; one that repeats a source is refused (422) with nothing
  written.
- **Search serves one version of a document.** A write stores the new version's chunks
  before it retires the earlier version's, so both are stored as live for a moment.
  Under the ClickHouse authority a search serves, for each `source_uri`, the newest
  version among the passages it ranked: the older one until the new passages rank, the
  newer one after, never both. A lexical search whose ranking ran before the new
  version's postings were stored and whose row read ran after the earlier version was
  retired returns no passage of that document. A search
  [ordered by date](#ordering-by-date) serves the live version dated latest. Under the
  Postgres authority it serves the document's current version: a version still being retired, a deleted document whose delete is
  not published yet and a write not committed are left out, and a document written
  before its namespace had heads serves every version ClickHouse holds, one hit per
  chunk. `knowledge.search` counts the passages it left out in `stale_dropped` under
  either authority
  ([knowledge search](../architecture/storage-authority.md#knowledge-search)).
- **A grep call returns at most 1,000 lines.** It reads at most 64 MiB of text a
  statement and 512 MiB a call, starts reading no more documents after about 2 seconds
  and returns a matching line of at most 500 characters; a pattern holds at most 500
  characters and a call takes at most 8 prefixes ([grepping lines](#grepping-lines)).
- **The citation check reads the live document only.** A quote of a revision that is no
  longer live, of a document over 512 KiB or of a connected source's passage answers
  `unchecked`, and `found` does not say the passage supports a claim
  ([checking a quote](#checking-a-quote)).
- **Knowledge is not belief-revised.** Two documents can contradict each other; Loom
  flags identical content, not conflicting content. Claims that must be judged against
  each other belong in memory.

## Related

- [Unified search](./unified-search.md) — `loom_search`, which includes the knowledge
  section.
- [Search and ask](./memory/search-and-ask.md) — how `memory.ask` cites documents.
- [Retention and erasure](./memory/retention-and-erasure.md) — what erasure removes.
- [Stewardship](./memory/history-and-provenance.md#stewardship) — who answers for a
  document, and a person's review of the text `knowledge.get` returned.
- [The dashboard](./dashboard.md#documents) — the Documents page lists the documents of
  one place or of every place the person reads (`knowledge.list` with `namespaces`),
  uploads and downloads them, and finds a passage inside them, cited by revision and
  place.
- [Plans and handoffs with Loom](./plans-and-handoffs.md) — where work in progress
  goes instead of a document.
- [Bring a document corpus from another search system](../guides/bring-a-document-corpus.md)
  — which source, filter and check serves each part of a move.
- [Memory architecture](../architecture/memory-architecture.md) — the chunk and
  document tables from the inside.
