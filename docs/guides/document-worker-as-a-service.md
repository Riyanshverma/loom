# A document worker as a service

A team's shared index has no agent and no person whose machine could sync it. An
operator runs the document worker as a service instead: one process with a service
account's token for Loom and, for each reader, the origin and the credential file its
profile names. This guide deploys it: write a profile, mint the token, assign the
source, start the process and read the status.

The worker is `loom-source-sync`, an entry point of the `loom-source-worker` package
([source worker](../../source_worker/README.md#running-the-sync-worker)). It claims the
sources assigned to its service account, up to `turn_concurrency` turns at once, over
`POST /v1/{op}`. It opens no listener, writes no file and keeps no state: Loom holds
each source's checkpoint and status. What it holds and what it is trusted with are in
the [worker boundary](../architecture/mcp-source-worker-boundary.md#the-sync-worker).

## 1. Write a profile and print its digest

A profile is a JSON file: the reader to run and that reader's configuration.

```json
{
  "reader": "pages",
  "origin": "https://docs.example.com",
  "credential_file": "/run/loom-source-sync/credentials/docs-token"
}
```

- `reader` names a reader class the worker runs. A reader is registered under its name
  in `READERS` (`source_worker/loom_source_worker/service_backend.py`). The package
  registers `sitemap`, for
  [a public documentation site](#a-public-documentation-site-from-its-sitemap), `table`,
  for [a table of documents](#a-table-of-documents-in-a-teams-own-clickhouse), and
  `http_mapped` and `mcp_mapped`, for
  [an upstream read through a mapping](#an-upstream-read-through-a-mapping); a deployment
  adds its own there, as `pages` is here. The other keys are the reader's.
  A reader class is called with the profile and the keywords `transport`, `resolve` and
  `paced`: what it sends every request with, what it resolves the origin's name with,
  and whether a request waits for a delay or a pace of the upstream.
  [Qualification](#qualify-a-profile) replays a recording through them, with `paced`
  false since a recording answers at once, so a class that takes only the profile fails
  `harness_error` on each claimed word whose check reads through a reader. Each reader
  a class builds sets `budgeted`, whether the turn paces its steps to the source's share
  of the upstream budget, and `absence_retires`, whether a complete listing retires
  the copies it leaves unnamed (`True`, as the package's `sitemap` reader sets it). The
  turn reads both, and a reader without them stops the worker. A reader whose removals
  count only once [qualification](#qualify-a-profile) proved them also sets
  `removal_needs_proof` true (`sync_types.RemovalNeedsProof`).
- `origin` and `credential_file` are the same for every reader: the upstream's
  `https://host[:port]`, and a file that holds its bearer credential. The worker sends
  the credential only to `origin` and follows no redirect. Leave both out for a reader
  that needs neither. An `http` origin is admitted only at a loopback address written
  as a literal, such as `http://127.0.0.1:8123`, and never beside a `credential_file`.
  A `credential` block in place of the file has the worker mint the token with OAuth
  [client credentials](#client-credentials).

Put the file in the directory the settings name as `profiles_dir`, then print its
digest with the worker version that will run:

```bash
LOOM_SOURCE_SYNC_CONFIG=/etc/loom-source-sync/settings/config.json loom-source-sync --check
```

Each line is a profile's digest and its file name. `--check` parses the settings and
every profile, sends no request and needs no token. The digest is the SHA-256 of the
profile's canonical JSON, so it changes with any value and not with spacing or key
order. The worker claims only a source whose `profile_digest` is the digest of a file
there, so a profile nobody mounted reads nothing.

## 2. Mint the service account's token

The worker calls Loom as a service account: only a service account calling as itself
is answered a turn. Give its token the `writer` role on each namespace it syncs and no
role elsewhere ([tokens and grants](tokens-and-grants.md)):

```bash
loom mint-token --service-account --subject sa:docs-sync --org acme \
  --namespaces team-docs --roles writer --ttl-days 30
```

Store the token in the secret store that mounts it as the settings' `loom_token_file`:
a regular file owned by root or the worker's user, with mode `0400` or `0440`. The
worker reads the file before each request, so replacing the file rotates the token
without a restart.

## 3. Assign the source

A namespace administrator, not the service account, assigns the source to the service
account's subject with `knowledge.source.worker_assign`
([a service account's source in a shared namespace](../features/knowledge.md#a-service-accounts-source-in-a-shared-namespace)):

```bash
loom knowledge source assign --namespace team-docs --name handbook \
  --worker-subject sa:docs-sync --reader pages --ref docs --generation 1 \
  --profile-digest <the digest of step 1> --selection listed --item <the container's id>
```

| Field            | For a service                                                                                               |
| ---------------- | ----------------------------------------------------------------------------------------------------------- |
| `namespace`      | A shared namespace: every reader of it reads every copy, so assign only what all of them may read upstream. |
| `worker_subject` | The subject of the token of step 2.                                                                         |
| `reader`         | The profile's `reader`. A source approved on a profile for another reader ends `blocked`.                   |
| `profile_digest` | The digest of step 1.                                                                                       |
| `ref`, items     | Names a person reads in Loom. The reader's origin and credential come from the profile, never from these.   |

## 4. Start the worker

The settings file, named by `LOOM_SOURCE_SYNC_CONFIG`:

```json
{
  "loom_origin": "https://loom.example.com",
  "loom_token_file": "/run/loom-source-sync/credentials/loom-token",
  "org": "acme",
  "profiles_dir": "/etc/loom-source-sync/profiles",
  "poll_seconds": 60,
  "documents_per_turn": 500,
  "batch_entries": 500,
  "turn_concurrency": 1
}
```

`loom_ca_file` names PEM roots for a Loom served under a private CA.
`call_timeout_seconds`, from 1 to 120 and 30 by default, bounds each upstream call of a
mapped reader: the connection, the answer's headers and its whole body. An unknown key, a
`loom_origin` that is not `https://host[:port]`, a `profiles_dir` that cannot be listed,
a file that is not a profile, a profile its reader does not admit and a token file that
cannot be read stop the process when it starts, with a message that names no value
([settings](../../source_worker/README.md#running-the-sync-worker)).

Run `loom-source-sync`, or the `source-sync` profile of `source_worker/compose.yaml`,
or the chart's second Deployment
([the sync deployment](../../source_worker/chart/README.md#the-sync-deployment)):

```bash
helm upgrade --install docs-sync source_worker/chart -f sync-values.yaml
```

The Pod has no Service and no ingress rule, and its egress is limited to the DNS servers
and HTTPS destinations the values list: Loom and each profile's origin.

A process runs `turn_concurrency` turns at once, 1 to 16, each claiming a source of its
own: Loom holds a source to one turn whatever claims race. Raise it when many sources
are due and each turn spends its time waiting on its upstream; the turns at once share
the namespace's rate limits and each upstream's budget. Each turn holds its own uploads
waiting for a batch, up to 16 MiB of JSON, and the answer its reader is reading, up to
64 MiB from a table, so raise the Pod's memory limit with the turns: `sync.memoryLimit`
in the chart, 512 MiB by default. A second process under the same subject only claims
what the first left; for more throughput beyond that run more processes under more
service accounts, each with its own assignments. A subject is offered 2,000 sources at
most.

## How the worker runs

- After a turn that ended, the next claim follows at once. When nothing is due the
  worker waits what the claim answered, `poll_seconds` at most. A turn that a rate limit
  of Loom ended is followed by the wait that answer asked, `poll_seconds` at most.
- A turn moves its source on once it finishes a page, or once Loom stores one of its
  uploads or answers `unchanged` for a copy it held. An upload Loom keeps out is
  answered `unchanged` too, and moves nothing on. A turn the `pacing` cut sends the
  batch of the page it cut before it is judged.
- The turns of one mapped profile that run at once (`turn_concurrency`) share its
  `pacing`: together they start requests no faster than `requests_per_second`, with at
  most `concurrency` of them in flight.
- A turn that a mapping's `pacing` ended leaves its profile out of the claims until its
  next request may start, in two cases: it moved nothing on, or that request may start
  so late that a turn claimed then would leave it less than `call_timeout_seconds`.
- While a profile is left out, the other profiles' sources are claimed. When none of
  them is due, the worker waits for the first profile left out, `poll_seconds` at most.
- After any other turn the pace ended, the profile's next turn waits for the pace.
- A turn that moved nothing on ends `timeout` when the `pacing` alone would have cut it:
  one interval for each of its own requests since its listing's first already reaches
  the turn's end at the request it cut. The `pacing` then leaves a turn too few
  requests to read on. A wait for a qualification, the share or another turn's
  requests, or a slow answer, does not count.
- A turn uploads `documents_per_turn` documents at most and ends `importing` when more
  are left; the next turn goes on from the checkpoint.
- A turn sends its uploads in batches of `batch_entries` documents at most, one write
  of the namespace's rate each, and sends each batch before the commit that moves the
  checkpoint past its documents. A Loom whose claim answer does not list `put_batch`
  gets one put a document, one write each; while an upgrade rolls, a replica of the
  build before answers a batch 404 and the turn goes on by put
  ([sync worker](../../source_worker/README.md#running-the-sync-worker)).
- A document whose upload is over the request cap of Loom (`LOOM_MAX_REQUEST_BYTES`) or
  of a proxy in front of it is counted `too_large`, and the turn goes on.
- A worker that puts originals (no reader shipped with this worker sends one) uploads a
  document's file in place of its text once Loom's claims list `originals`
  ([a source worker's originals](../features/knowledge.md#a-source-workers-originals)).
  While it uploads one, or a put reads a transcript original back, each Loom process holds
  up to five times
  [`LOOM_KNOWLEDGE_SOURCE_WORKER_MAX_ORIGINAL_BYTES`](../reference/configuration.md#server-side-ingestion-knowledgeupload-knowledgeingest)
  in memory (1.25 GiB at the default), apart from plain uploads: lower the setting on a
  small pod. A proxy in front of Loom must take bodies up to that cap on
  `/v1/knowledge.upload` ([proxy and TLS](../operations/deployment.md#proxy-and-tls)).
- An upload carries the document's text, its media type (`text/plain` or
  `text/markdown`) and the reader's tags for it. Loom stores the tags after the three
  that mark the copy as its source's (`source-kind:design_doc`, `source:<name>`,
  `source-id:<id>`), and they filter the Documents list and a search as any document tag does.
  An upload with more than 32 tags, a tag over 64 characters or a tag that starts with
  `source:`, `source-id:` or `source-kind:` is refused: the document is counted
  `failed`, and the turn goes on.
- A new revision of a document whose title, text and tags did not change costs one
  fetch and one document row. Loom embeds nothing, writes no chunk and retires no
  version: the copy takes the upload's revision and link, keeps the date its text last
  changed, and the turn counts the document `unchanged`. An edit to spacing, line
  breaks or compatibility characters alone is a change of text: the copy is stored
  again whole, with the text as the source has it. The next turn finds the revision on
  the copy and does not fetch the document. A deploy that changes every revision of a
  site and no text therefore costs one row a page.
- A document on the source's exclusion list is not stored and costs no fetch. Each
  claimed turn names the listed documents, and the worker drops them from the listing:
  one is not read, not uploaded, in none of the turn's counts and takes none of
  `documents_per_turn`. The worker keeps no list, so a change holds from the source's
  next turn with no restart. A worker that does not read the claim's list still reads
  the document when a listing names it: Loom answers the upload `unchanged` and writes
  nothing, and the turn counts it `unchanged` and goes on.
  `loom knowledge source exclude` puts a document on the list and takes it off
  ([excluding documents from a source](../features/knowledge.md#excluding-documents-from-a-source)).
- A full turn whose listing no longer names more than a tenth of the source's copies
  (`LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX`) retires none of them: Loom answers the
  commit with the number it held, and the worker reports no further absent document in
  that turn. The turn still ends `ok`, and its uploads go on
  ([a held retirement](#a-held-retirement)).
- Upgrade Loom before the worker. A Loom one release behind the worker ignores an
  upload's `tags`, so a copy written through it carries its source's three tags alone
  until the document's next revision is uploaded. It also holds no retirement: a turn
  through it retires every copy the listing no longer names.
- `SIGTERM` stops the process. A request to Loom in flight is awaited to its answer and
  none is sent after it; a wait a rate limit or a mapped reader's pace asked for ends at
  once. A turn that is reading its upstream goes on until its next request to Loom,
  within the turn's lease, and is cut with the process when that outlasts the grace
  period: a read holds no write. The turn's lease ends by its age
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, 600 at the default), and the next
  claim resumes the source from the committed checkpoint.
- A call to Loom that fails during a turn, as it does while Loom restarts, ends the
  turn. When the turn's last commit still lands, as on another replica, the source shows
  `failed` with the reason `internal` and is retried after its wait. When it does not
  land, the turn's lease ends by its age. In both cases the next turn resumes from the
  committed checkpoint.
- A Loom that does not serve the turn ops is asked again every `poll_seconds`.
- A turn paces its reader's steps (a page of the listing, a fetch, a removal or move
  check) to the share of the connection's rate Loom answers it, renews that share while
  its reader reads, and reports the upstream's rate-limit answers so every caller of the
  connection waits as asked
  ([pacing](../architecture/document-sources.md#a-worker-subjects-turn)). A Loom one
  release behind answers no share, and the turn paces as its reader does. A table
  source is paced only to a rate a namespace admin declared for it.
- The log has one line a turn: the source's namespace and name, its reader, the
  outcome, the upstream calls of a mapped reader and the counts, and for a turn a share
  paced a second,
  `budget: rps=<r> renewals=<n> paused=<s>s`. A turn that an error from Loom ended has
  one more, `source turn failed: source='<namespace>/<name>' code=<CODE>`, and one
  whose last commit failed has
  `source turn not committed: source='<namespace>/<name>' code=<CODE>`, each with the
  code as for a claim that fails (below). No claim, title, text or header value is
  logged, and the process has no health endpoint.

How old a copy can be, and when Loom retires the copies of a source no turn verified,
is the same as beside a host
([how old a copy can be](document-worker-beside-a-host.md#how-old-a-copy-can-be)).

## Read the status

`knowledge.source.list` shows the source's `sync.status` to every reader of the
namespace, and the dashboard's source row shows the same
([every status](../features/knowledge.md#a-source-assigned-to-a-worker-subject)). For a
service:

| `status`          | `reason`                                                                  | For a service                                                                                                                                                                                                                                                                                                    | Remedy                                                                                                                                                                                                                                                                                                                                                                                                           |
| ----------------- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ok`, `importing` |                                                                           | The worker reads the source; `importing` goes on with the next turn.                                                                                                                                                                                                                                             | None.                                                                                                                                                                                                                                                                                                                                                                                                            |
| `needs_reconnect` |                                                                           | The profile's credential or password file could not be read, or the upstream refused the credential.                                                                                                                                                                                                             | Replace the credential in the secret store, then run `sync_now`.                                                                                                                                                                                                                                                                                                                                                 |
| `blocked`         | `mapping_changed`                                                         | The assignment's `reader` is not the reader of the profile with its digest, or the reader refused it, or a mapped column is missing, not granted to the user or of another type, or a column the profile's `fields` keep is missing or not granted to the user, or the table shows the user none of its columns. | Correct the assignment, or mount the changed profile and assign the source with its digest. For a column, fix the column or the profile's mapping, or grant the user `SELECT` on the column; for a table that shows none, grant the user `SELECT` on the table. Check it with `loom-source-sync table-check`, then run `sync_now`.                                                                               |
| `blocked`         | `api_version_changed`                                                     | The upstream reports another API version than the profile's mapping was reviewed against.                                                                                                                                                                                                                        | See [the upstream's API version](#the-upstreams-api-version).                                                                                                                                                                                                                                                                                                                                                    |
| `blocked`         | `tool_not_allowed`                                                        | The worker holds the profile and has no reader class of that name.                                                                                                                                                                                                                                               | Run a worker build that registers the reader, then run `sync_now`.                                                                                                                                                                                                                                                                                                                                               |
| `blocked`         | `tool_not_allowed`                                                        | A `table` profile does not name the source's namespace or item, its access mode is not the assignment's, its user is not read-only or holds more than read grants, or a namespace profile's table has access columns.                                                                                            | See [what ends a table turn](#what-ends-a-table-turn-and-what-is-counted).                                                                                                                                                                                                                                                                                                                                       |
| `failed`          | `rate_limited`, `upstream_unavailable`, `timeout`, `protocol`, `internal` | Loom, the upstream or the reader failed.                                                                                                                                                                                                                                                                         | None for a failure that passes: the turn is retried by itself, each wait twice the last up to six hours. For an `internal` that repeats, the worker's log names the code each such turn ended on (`source turn failed`): `MODEL_ENDPOINT_INSECURE` is an embedding call Loom does not send for its endpoint, see `model_endpoint_insecure` in `/v1/health` ([monitoring](../operations/monitoring.md#v1health)). |
| `revoked`         |                                                                           | The reader reported that access was withdrawn; Loom retired the source's copies.                                                                                                                                                                                                                                 | Assign the source again.                                                                                                                                                                                                                                                                                                                                                                                         |

A document whose text a [required regression suite](../features/regression-suites.md#a-document)
holds is counted `failed` by the worker, and its turn goes on. The source's status
lists it in `sync.checks_held` with its address and the hash to record results for, and
counts it in `sync.checks_held_total`
([turns](../features/knowledge.md#a-source-assigned-to-a-worker-subject)).

A source that shows no status and no `sync.last_synced_at` was never claimed. The
worker is not running, its token does not hold the writer role on the namespace or is
not a service account's own, its subject is not the assignment's `worker_subject`, or
no file in `profiles_dir` has the assignment's `profile_digest`: `loom-source-sync
--check` prints the digests the worker holds.

A worker whose claim fails syncs nothing and shows no status either. Its log has the
line `source claim failed: code=<CODE>`, once a day for each code: `AUTH_INVALID` for a
token Loom does not accept, such as one that expired, `UNAVAILABLE` when Loom cannot be
reached or the token file cannot be read, and `UNREADABLE` for an answer the worker
cannot read: one that is not Loom's, such as a proxy's error page, or one of Loom's
that the worker's build does not read. Any other code is the error code Loom answered
the claim with.

### A held retirement

A listing that comes back short, as after a filter changed at the upstream or the
account lost a section, would retire every copy it no longer names. Loom holds that
retirement when it is more than a tenth of a source of 20 copies or more: the source
stays `ok`, every copy is still served, and its `sync` shows the count.

```bash
loom knowledge source list --namespace team-docs
```

```text
HELD handbook: 500 of 1000 documents are no longer listed and were not retired. Check the source, then accept the loss: loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
```

The line is printed on standard error, beside the JSON answer, whose entry carries
`sync.absent_held` (500), `sync.copies` (1000) and `sync.last_full_at`, when the last
full listing completed.

1. Check the upstream: the profile's filter, the credential's reach, the section the
   documents were in. When the listing recovers, the next full turn clears the count
   and nothing is retired. A count that clears after a listing that took more than one
   turn says nothing yet: read it again after the next full turn.
2. When the documents did leave the source, accept the loss as the subject that assigned
   the source, or as a platform admin:

   ```bash
   loom knowledge source sync-now --namespace team-docs --name handbook --accept-absent
   ```

   The worker's next turn is full and retires every copy its listing no longer names.
   The acceptance holds for that one turn, also when the turn's time ends before its
   worker found which copies the listing no longer names
   ([a page that moved](#a-page-that-moved)): the turn then retires nothing, the count
   stays, `sync.cut_reason` reads `absence_check` and the `HELD` line says that the last
   turn ran out of time. Send the acceptance again: its turn runs the check again.
   When that turn ends with `absence_check` too, the check does not fit in one turn.
   Narrow the profile's filter so the listing names fewer documents (`include_prefixes`
   and `exclude_prefixes` for the `sitemap` reader), raise the source's `max_documents`
   when the source is at its limit, or give a turn more time
   (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`), then send it again.

`LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` sets the share for the deployment, between 0
and 1; at 1 no retirement is held
([configuration](../reference/configuration.md)).

## Draft and check a spec

The `loom-source-spec` skill of the coding-agent plugins
(`/clickhouse-loom:loom-source-spec` under Claude Code, `$loom-source-spec` under Codex)
drafts a read mapping from the API reference you give it, and writes a profile only for a
reader you name. It maps read calls only, writes a credential only as the path of a file
you mount, and runs `spec-check` until the files pass, at most three rounds. It calls no
upstream: recording fixtures and qualifying on them stay with you, where the credential
is. The profile of the `http_mapped` or `mcp_mapped` reader holds the mapping at its
`mapping` key ([an upstream read through a mapping](#an-upstream-read-through-a-mapping)).

`spec-check` reads a mapping, a profile or both, offline:

```bash
loom-source-sync spec-check mapping.json --profile profile.json
loom-source-sync spec-check --profile /etc/loom-source-sync/profiles/docs.json
```

It reads only the files it is given: no settings file, no connection, and never the
credential file a profile names, which is held to be an absolute path and not opened.
When both files pass, it prints each one's digest, the value a source is assigned:

```text
ok 0089bcb117000e0cc2cd0fe3349e763da4b9f3fe480e229b0f54bb3902f8a7e0  mapping.json
ok d34bce3602eac7f89290867918809f64e3475b949c37ff2726510d6a805d65ea  profile.json
```

Otherwise each line names the file, the JSON path of the key at fault, the reason and
a code, one line for each key:

```text
mapping.json: $.fetch.http: a call names no credential header: the worker adds it (invalid)
mapping.json: $.fetch.http.headers.Authorization: a credential's value: name a file the operator mounts instead (credential_inline)
mapping.json: $.list.items_path: Field required (missing)
mapping.json: $.removed: Field required (missing)
```

| Code                | The key at the path                                                                                                                                                                                                                                                                                |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `missing`           | is required and absent                                                                                                                                                                                                                                                                             |
| `invalid`           | is not of the format: an unknown key, a wrong type, a rule of the format or of the profile's reader                                                                                                                                                                                                |
| `credential_inline` | holds a credential: a key named like a secret, token, password, private, access or API key, credential or authorization with a value written in the file, a value that starts `-----BEGIN`, or a value a request may carry that starts `Bearer ` or `Basic ` and a token; either start in any case |
| `budget:<rule>`     | breaks a rule of the mapping's [complexity budget](../architecture/source-mapping.md#the-complexity-budget)                                                                                                                                                                                        |
| `too_large`         | the file is over its size bound and is not parsed                                                                                                                                                                                                                                                  |

Every value is read for a PEM block. Only a value a request may carry is read for a
scheme: one in a call's `path`, `query`, `headers`, `body` or `arguments`, in a live
operation's `golden` parameters or a parameter's `enum`, which fill its call, or in a
profile's reader keys other than `drop_leading_blockquote_prefix`. Free text, such as a
matcher's `text_prefix` or a live operation's `description`, may start with `Bearer` or
`Basic`.

A line never shows a value, since a spec may hold a token pasted by mistake. The
command exits 0 when nothing is found, 1 with a finding, and 2 for a usage error or a
file that cannot be read. `qualify` runs the same checks on its `--mapping` or
`--profile` before it builds a reader, and exits 2 with the same lines on standard
error.

## Qualify a profile

A source's mode rises only on the capability words a qualification proved
([qualification](../architecture/source-contract.md#qualification)). A profile claims
its words in a `conformance` block and names the fixtures they are judged on:

```json
{
  "reader": "pages",
  "origin": "https://docs.example.com",
  "credential_file": "/run/loom-source-sync/credentials/docs-token",
  "conformance": {
    "words": ["listing", "revisions", "removal_evidence"],
    "fixtures": "/etc/loom-source-sync/fixtures/docs",
    "fixtures_sha256": "<the digest of the fixtures directory>",
    "scopes": ["pages:read"]
  }
}
```

- `words`: the words the reader claims, each once.
- `fixtures`: an absolute directory recorded from the upstream: a `manifest.json` that
  says what each word's check expects, and the exchanges of epoch `e0`, before a few
  seeded changes, and `e1`, after them
  ([conformance fixtures](../architecture/source-mapping.md#recording-fixtures)).
- `fixtures_sha256`: the directory's digest, which `--fixtures-digest` prints. Fixtures
  that do not match it fail every claimed word. The block is part of the profile, so
  pinning other fixtures changes the profile's digest: a new profile for the source,
  which takes effect only once it qualifies and is approved
  ([qualify and approve a revision](#qualify-and-approve-a-revision)).
- `scopes`: the scopes the profile's credential was granted, for `service_auth`.

Beside the block, a profile may declare a `link_pattern`: a link with one `{id}`, such as
`https://docs.example.com/pages/{id}`, that names the document a link a person pastes
points at ([the link pattern](../architecture/source-contract.md#the-link-pattern)). Both
stages check it on the fixtures: each fixture document's link must resolve to its own
id. The pattern is part of the profile's digest too.

Print the digest, then qualify the profile on its fixtures, and then against its
upstream with its own credential:

```bash
loom-source-sync qualify --fixtures-digest /etc/loom-source-sync/fixtures/docs
loom-source-sync qualify --offline --profile /etc/loom-source-sync/profiles/docs.json
loom-source-sync qualify --live --profile /etc/loom-source-sync/profiles/docs.json
```

Both stages first build the profile's reader class over each recorded epoch with the
`transport`, `resolve` and `paced` [a reader class
takes](#1-write-a-profile-and-print-its-digest): the recording answers every request,
and no delay or pace between requests is waited. The profile the class is given sends
through the recording too, so a reader that sends its credential through the profile's
`upstream` reaches no origin. An `mcp_mapped` profile's recording holds tool calls
rather than HTTP exchanges (`"transport": "mcp"`), so its reader calls the recorded
tools through its mapping instead, with no session and no wait between calls. A mapped
profile's reader reads its clock at the time the manifest's `clock` names, so a listing
of what changed since asks the time the recording asked. `--live` then reads the
upstream with the reader the worker runs. A mapped profile's live
operations run the same way: on each recorded epoch with no wait, then against the
upstream at the pace of the profile's readers. A live check whose next request that pace
would start only past the check's deadline fails `deadline`, as one that ran out of time
does: the upstream was not asked.

The profile is read as the source it will serve. A reader that serves only the
namespaces and items its profile names, as the `table` reader does, needs them named as
the assignment will: `--namespace team-docs --item acme/widgets`, or `--item '*'` for a
table without a `container` column. A recording whose manifest names a `scope` is read as
that item. Without them such a reader fails each word `reader:tool_not_allowed`.

Each claimed word prints a line: the word, `proven` or `failed`, and for a failure the
rule it broke, a code such as `transient_gone:rate_limited` or `fixture_miss`. A declared
link pattern prints a `link_pattern` line after the words, with the rule it broke and the
fixture file it broke on, never a link or an id. `--json` prints the report instead, the
pattern's check as `link_pattern_check`. The command reads no settings file and calls no
Loom op. It exits 0 when every claimed word is proven and a declared link pattern passed,
1 when one failed, and 2 for a usage error, a profile that cannot be read, one
[`spec-check`](#draft-and-check-a-spec) refuses, or one with no `conformance` block.

Before a mapping reads an MCP server, `--mcp-conformance` runs the read-only scenarios
of the MCP conformance suite against it. From a checkout of the repository, install the
pinned suite once with node 22, then name the server's URL and the file that holds its
bearer token:

```bash
npm ci --prefix source_worker/conformance-suite --ignore-scripts
loom-source-sync qualify --mcp-conformance source_worker/conformance-suite \
  --url https://mcp.example.com/mcp --credential-file /run/loom-source-sync/credentials/mcp-token
```

The suite talks to a relay on a loopback address, which adds the token and sends on
only the handshake, `ping`, `tools/list` and the session's GET and DELETE, so no
scenario calls a tool. The command prints `mcp_conformance passed`, or `failed` or
`not_run` with a code, and exits 0, 1 or 2. With `--json` it also names, as `output`, a
file only you may read that holds what the suite printed: the scenario that failed and
why, which can quote the server
([the MCP conformance suite](../architecture/source-contract.md#qualification)).

The worker runs the same check on the source: once the source is assigned the
profile's digest, Loom asks its turns to qualify until a report for that digest is
stored, at most once a day, and the turn's last commit carries the report. The check
runs before the turn's listing, within 300 seconds. Each request of its live checks
waits for the turn's share of the upstream budget as the listing's do, and a rate limit
the upstream answers ends the turn. A report that failed a word on what a later run may
not meet, such as a live check the upstream answered with a rate limit, is asked for
again a day later. A report whose time ran out is asked for once more, and after a
second in a row not again until the profile's digest changes: the live checks of a
`sitemap` profile wait its `delay_ms` about nine times, so one above 30,000 may not
finish them. The catalogue shows each word declared and proven, and to a namespace admin
the reason a word is not.

## Qualify and approve a revision

A new profile for an assigned source, with other fixtures, words, contract or link
pattern, is a revision: the source keeps reading through the assigned profile until the
revision qualified under its own digest and a namespace administrator approved it
([revisions](../architecture/source-contract.md#revisions)).

1. Write the revision as a new file in `profiles_dir`, beside the assigned profile, and
   print its digest with `loom-source-sync --check`
   ([step 1](#1-write-a-profile-and-print-its-digest)). Restart the worker so it holds
   both digests; a worker of a build that does not qualify revisions needs an upgrade
   first.
2. As a namespace administrator, ask for its qualification:

   ```bash
   loom call knowledge.source.sync_now --org acme --namespace team-docs name=handbook \
     qualify:=true profile_digest=<the revision's digest>
   ```

   The worker's next turn of the source runs the harness on the revision, lists nothing,
   and records the report beside the assigned profile's. A qualification of the assigned
   profile asked for at the same time or later runs first. A turn that ends with no
   report, or never ends, is tried again a day after it started; ask again to run it at
   the next turn. `knowledge.source.inspect`
   shows it to a namespace administrator as `contract.revision`, with `approvable` and
   the `refusal` an approval would get now.

3. Approve it: assign the source again with the revision's digest, the other fields
   unchanged. The assignment is refused `revision_unqualified` until a live report of
   the revision is recorded, `link_pattern_failed` while its link pattern failed its
   check or was never checked, and `rung_unproven` while it does not prove the words of a
   rung an administrator chose on the source's card; a rung the call sends is checked as
   on any change. The revision's terms and lag bounds cut a rung chosen on the card
   rather than refuse the approval. A rung nobody chose is computed from the proven
   words, so it follows the revision's. Once accepted, the revision's report, contract
   and link pattern are the source's, and the old profile can be removed from
   `profiles_dir`.

## A public documentation site from its sitemap

The `sitemap` reader keeps a searchable copy of a public documentation site. It needs
no credential: it lists the pages the site's sitemap names and reads each page as any
visitor of the site would. The copy is ranked with everything else in the namespace and
answers while the site is down.

### The profile

```json
{
  "reader": "sitemap",
  "origin": "https://docs.example.com",
  "sitemap_path": "/sitemap.xml",
  "include_prefixes": ["/guide/", "/reference/"],
  "exclude_prefixes": ["/guide/archive/"],
  "max_pages": 5000,
  "max_page_bytes": 1000000,
  "delay_ms": 200,
  "path_tag_segments": 1
}
```

| Key                              | Value                                                                                                                      |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `origin`                         | The site's `https://host[:port]`. Required. A profile with a `credential_file` is refused.                                 |
| `sitemap_path`                   | The path of the sitemap or of the sitemap index. Default `/sitemap.xml`.                                                   |
| `include_prefixes`               | A page is listed when its path starts with one of these. Default `["/"]`.                                                  |
| `exclude_prefixes`               | A page whose path starts with one of these is not listed. Default none.                                                    |
| `max_pages`                      | The pages one listing names at most, 1 to 50,000. Required.                                                                |
| `max_page_bytes`                 | The bytes read of one page, 1 to 4,000,000. Required.                                                                      |
| `delay_ms`                       | The wait before each request after a turn's first, 200 to 60,000 milliseconds. Default 200.                                |
| `path_tag_segments`              | The leading path segments [a page is tagged with](#search-one-section-of-the-site), 0 to 3. Default 0, which sends no tag. |
| `markdown_alternate`             | Where a page's [Markdown source](#markdown-sources) is read first. Default none: every page is read as HTML.               |
| `follow_redirects`               | `never`, or `same_origin` to follow [one redirect on the origin](#a-page-that-moved). Default `never`.                     |
| `drop_leading_blockquote_prefix` | The start of a [Markdown source's leading note](#a-leading-note) left out of its copy, 1 to 100 characters. Default none.  |

Every path starts with one `/`. An unknown key, a value outside its range and a missing
bound stop the process when it starts, as for any profile its reader does not admit.

Print the profile's digest as in step 1, then assign the source with one item, the
origin, which is the name a person reads in Loom. The reader asks the profile's origin,
never the item:

```bash
loom knowledge source assign --namespace team-docs --name product-docs \
  --worker-subject sa:docs-sync --reader sitemap --ref docs --generation 1 \
  --profile-digest <the digest> --selection listed --item https://docs.example.com
```

### What a turn does

- **It lists the sitemap.** The reader reads `/robots.txt`, then the file at
  `sitemap_path`. A sitemap index is followed one level. Each `<loc>` is one document
  when it is on the profile's origin, under an include prefix and no exclude prefix,
  and left to the reader by `robots.txt`. The document's id is the URL's path and query,
  its link is the URL, and its revision is its `<lastmod>`.
- **It reads what changed.** A page whose copy has the listed `<lastmod>` is not
  requested. Any other page is fetched with one GET, converted to Markdown text and
  uploaded as `text/markdown`, with the tags `path_tag_segments` asks for. A page with
  a [Markdown source](#markdown-sources) is stored as that source. Otherwise the title is
  the page's `<title>`. The text is that of `<main>`, of the `<article>` elements in a
  page without `<main>`, and of the body otherwise, without scripts, styles,
  navigation, page headers and footers, asides, forms, images and embedded media.
  Headings, nested lists, code blocks with their language, tables (as GFM tables) and
  link texts are kept, and the source's `sync.dropped_elements` counts by kind what the
  pages the last turn fetched left out, `{}` when it fetched none
  ([HTML conversion](../architecture/source-mapping.md#html-conversion)). A page without
  a `<lastmod>`, or with one that is not a date, is fetched every turn and uploaded when
  the SHA-256 of its text changed.
- **It retires what the site removed.** A copy is retired when its page answers 404 or
  410 while the sitemap answers before and after that answer, or when a sitemap that
  one turn read whole no longer names the page. A sitemap file that answered an error,
  ended before its last tag, was cut at a bound or names no page is not read whole, and
  neither is a listing that reached `max_pages` or took more than one turn. A turn
  reads 50 files of a sitemap index at most, so an index of more files is never read
  whole: a page it no longer names keeps its copy, and a copy is retired only when a
  page the index still names answers 404 or 410. A fetch that failed retires nothing.

The first import uploads `documents_per_turn` pages a turn and goes on from the
checkpoint, which holds a position in the sitemap and no address or text. Each turn
asks Loom only for the copies of the pages it lists, so a turn sends the same calls at
the start of an import and at its end. A batch of up to 500 uploads takes one write of
the namespace's rate, so the import is paced by the sitemap reader's fetches, one page
every `delay_ms`: at the default of 200 ms, 50,000 pages, the most a profile lists, take
about three hours. Against a Loom that takes uploads one at a time, each takes a write,
one every two seconds at the default: about 43,000 uploads a day.

A sitemap source is listed whole each turn. Assigned as above, without
`changed_since`, it is due once every
`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` (a day at the default). To copy a
change sooner, call `knowledge.source.sync_now` from the job that deploys the site.

### Search one section of the site

A site's sections are its paths: `/guide/...`, `/reference/...`. With
`path_tag_segments` set to 1, 2 or 3, a page's upload carries one tag for each of that
many leading segments of its path, `path:<segment>`:

| Page                       | `path_tag_segments: 1` | `path_tag_segments: 2`       |
| -------------------------- | ---------------------- | ---------------------------- |
| `/guide/install/linux`     | `path:guide`           | `path:guide`, `path:install` |
| `/Reference/api?version=2` | `path:reference`       | `path:reference`, `path:api` |
| `/changelog`               | `path:changelog`       | `path:changelog`             |
| `/`, the site's root       | none                   | none                         |

- A segment is tagged as the URL writes it, percent-encoding included, in lower case.
  The query is no segment, and two segments of one name give one tag.
- A segment over 59 characters is left out, because a tag holds 64 characters at most.
  The page is uploaded with its other tags.
- A copy keeps the tags of its last upload. A page whose revision did not change is
  not uploaded again, in a full listing too, so it takes its tags with its next change.
  On a source that already holds copies, a `path:` filter finds only the pages uploaded
  since the option was set.

The tags filter a search and the Documents list as any document tag does:

```bash
loom call knowledge.search --namespace team-docs query="rotate a token" \
  tags:='["path:reference"]'
```

`path_tag_segments` is part of the profile's digest, as every key is: set or change it,
print the digest again and assign each source with the digest `--check` prints.

### Markdown sources

A site that publishes the Markdown each page is built from gives a better copy than its
HTML: code blocks, tables and headings as their author wrote them. With
`markdown_alternate`, the reader asks for a page's Markdown source before the page:

```json
"markdown_alternate": {"mode": "suffix", "suffix": ".md", "root_document": "index.md"}
```

| Key             | Value                                                                                                                                                    |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `mode`          | `suffix`, or `llms_txt` to read the site's index as well, which picks the form of a page's source (below). Required.                                     |
| `suffix`        | Added to a page's path to name its source: `/guide/install` reads `/guide/install.md`. A `.` and up to 15 lower-case letters or digits. Default `.md`.   |
| `root_document` | Added to a path that ends in `/`: `/docs/` reads `/docs/index.md`. Up to 64 letters, digits, `.`, `_` or `-`, not starting with `.`. Default `index.md`. |
| `index_path`    | The index `llms_txt` reads. Default `/llms.txt`.                                                                                                         |

- **A source is stored as written.** It is requested with
  `Accept: text/markdown, text/x-markdown` and read up to `max_page_bytes`. An answer
  of 200 in one of those media types is the page's document, its text byte for byte:
  the page's id, link, revision and tags, and as its title the first level-one heading
  outside a fenced code block, else the page's path.
- **Any other answer reads the page.** A source that is not found, redirects, answers
  500 or another media type, is compressed, is over `max_page_bytes` or names a
  character set the reader does not decode leaves the page to be read as HTML, as
  without the option. A page with a query has no source, and a source `robots.txt`
  disallows is not requested. A 429 or a 503 with `Retry-After` ends the turn, and
  another 5xx is an outage, as for a page.
- **`llms_txt` reads the index once a turn**, up to 1,000,000 bytes, for its Markdown
  links on the origin, a relative link read against `index_path`, and counts its links
  to another origin, by `http` or `https`. An index that is not found, fails, is
  compressed or that `robots.txt` disallows is counted as not read, and every page's
  source is then named by the `suffix` rule. Only a 429 or a 503 with `Retry-After` ends
  the turn: the index decides no page.
- **The index picks the form of a source.** Many sites serve a page at `/guide` and at
  `/guide/`, and publish its source as `/guide.md` or as `/guide/index.md`. A page whose
  source by the `suffix` rule the index does not link, but whose source in the other
  form it does, is read from the linked one: `/guide/` from `/guide.md`, `/guide` from
  `/guide/index.md`. Every other page is read as in `suffix` mode, and the index lists
  no page: the sitemap does.
- **A copy changes with its page.** A page with a `<lastmod>` is not read again until
  that changes, in a full listing too. On a source that already holds copies, such a
  page keeps its HTML conversion until its next change.

### A page that moved

With `follow_redirects: same_origin`, a page that answers 301, 302, 303, 307 or 308 is
read once more, at the path its `Location` names. That path must be on the profile's
origin, under an include prefix and no exclude prefix, and left to the reader by
`robots.txt`, and its answer must not redirect again; any other redirect counts the
page in `sync.unconverted`, as every redirect does under `never`.

The page is stored under the path it was read at, linked there, and read there as a
listed page is: with `markdown_alternate`, from its Markdown source first. A page
reached through a redirect and the same page listed itself so give one copy. Once that
copy is stored, or was already current, the copy at the listed path is retired, so a
search finds the page once. When the path the page moved to is on the source's
[exclusion list](../features/knowledge.md#excluding-documents-from-a-source), nothing
is uploaded and the copy at the listed path is retired all the same. The listed path
then holds no copy, so each turn requests it, follows the redirect and compares the
revision with the stored copy. A sitemap that names the new path in place of the old
one saves those requests.

Only the page's own answer tells where it moved. A page that fails at the path its
redirect names, such as a PDF, still names that path, and a full listing keeps the copy
there. A path that answers 404 or 410, or redirects again, names nothing, so a full
listing retires a copy there that the sitemap does not name.

After an upload answered `over_cap` or `over_budget`, the turn reads no listed page that
holds no copy, since it would store none. When its full listing then leaves a copy
unnamed, the turn asks where those pages live before it retires anything: one request a
page and one more for a page that redirects, with no body and no Markdown source read,
until every unnamed copy is found where a listed page leads. Each copy no listed page
leads to is retired, as without the option, and `moves_checked` counts the pages asked
about. Each request waits `delay_ms`, and a turn reads for
`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` less 30 seconds: 2,850 requests at the
defaults of 600 seconds and 200 ms, less those the turn made before. A turn whose time
ends first retires no unnamed copy, still ends `complete` and leaves `sync.cut_reason`
`absence_check`, so the source waits its interval before the next full listing asks
again. It keeps a
[held retirement](#a-held-retirement) held, and it answers an `--accept-absent` it
started with as any turn does: `sync.requested_at` is empty again, and
`sync.absent_held` and the `HELD` line stay. So a source at its limit whose sitemap
names more pages without a copy than one turn can ask about keeps the copies of pages
the sitemap no longer names, also after an `--accept-absent`, until its
`max_documents` is raised or its prefixes list fewer pages. Send the acceptance again
after that change.

As for a [Markdown source](#markdown-sources), a copy stored at the listed path before
the option was set stays until the page's `<lastmod>` changes.

### A leading note

Some sites open each page's Markdown source with a quoted note for its readers, such
as `> Note: this page is generated from the API definition.` With
`drop_leading_blockquote_prefix` set to `Note:`, the copy leaves it out. The note is the
first block of the source, after blank lines and at most one level-one heading, whose
first line starts with `>` and, after `>` and one optional space, with the prefix. Its
lines up to the next blank line, and the blank lines after them, are removed; every
other byte is kept, and a quote further down is never touched. The rule reads only a
[Markdown source](#markdown-sources), so a profile that sets it without
`markdown_alternate` is refused: a page read as HTML keeps its whole text, since the
conversion writes no `>` for a quote. A page without a `<lastmod>` takes its revision
from the text without the note. On a source that already holds copies, a copy loses its
note when its page's `<lastmod>` changes, as for a
[Markdown source](#markdown-sources).

### The reader's report

The last commit of each turn that reads the source reports the reader's options and
what it counted, which `knowledge.source.list` and `inspect` show as the source's
`reader_options` and `sync.reader_stats`
([the reader's report](../features/knowledge.md#the-readers-report)).
The options are `sitemap_path`, `max_pages`, `delay_ms`, `path_tag_segments`,
`follow_redirects`, `markdown_alternate`, without `index_path` in `suffix` mode, and
`drop_leading_blockquote_prefix` as `true` or `false`: the prefix lists and the note's
text stay in the profile. A counter is reported when the turn counted it:

| Counter                          | Counts                                                                                                                           |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `markdown_stored`                | Pages read from their Markdown source.                                                                                           |
| `markdown_fallback`              | Pages read as HTML because their Markdown source was not read.                                                                   |
| `index_foreign`                  | Links of the index to another origin, by `http` or `https`, which are not used.                                                  |
| `index_unread`                   | An index that was not read: `robots.txt` disallows it, it answered anything but 200 that asks for no wait, or it was compressed. |
| `redirects_followed`             | Redirects followed: the path each named was requested.                                                                           |
| `redirects_refused_other_origin` | Redirects to another origin.                                                                                                     |
| `redirects_refused_excluded`     | Redirects to a path that the prefixes or `robots.txt` leave out.                                                                 |
| `redirects_refused_second_hop`   | Redirects whose target redirected again.                                                                                         |
| `moves_checked`                  | Pages without a copy asked where they live, in a turn at the source's limit ([a page that moved](#a-page-that-moved)).           |
| `leading_notes_stripped`         | Pages whose leading note was removed.                                                                                            |

### The reader's network rules

These hold for every profile. No profile key, setting or environment variable relaxes
one, and a test in `source_worker/tests/test_sitemap_reader.py` fails for each when it
does not hold.

- **One origin.** Every request goes to the profile's `https` origin. A `<loc>` on
  another host, scheme or port is not listed, and a path that names another host or
  holds a `..` segment is refused before a request. A redirect is followed only with
  `follow_redirects: same_origin`, one hop to a page of the origin that the reader may
  read ([a page that moved](#a-page-that-moved)); any other redirect counts the page as
  unconverted. A Markdown source that redirects is not followed.
- **One public address a turn.** The origin's name is resolved once a turn, every
  request of the turn goes to that address, and the certificate is verified for the
  origin's name. An origin with a private, loopback or link-local address is not asked:
  the turn ends `failed` with `upstream_unavailable`.
- **One request at a time a turn.** A turn's next request waits `delay_ms`, and no
  profile sets less than 200. Turns of sources over one origin that run at once
  (`turn_concurrency`) each keep that pace, so the origin may get one request from each
  at once, and they share the upstream's budget.
- **Bounded reads.** A page is read up to `max_page_bytes`, `robots.txt` up to 500 KiB,
  and a sitemap file up to 50 MiB and 50,000 entries. The reader stops at the bound: a
  longer page is not copied, and a longer sitemap file is not read whole. A turn reads
  50 files of a sitemap index at most, and the next turn goes on from the checkpoint.
  A compressed answer is refused, so each bound counts the bytes that are parsed.
- **No declarations in XML.** A sitemap with a document type declaration or an entity
  declaration ends the turn at the declaration, before the parser reads what it
  declares.
- **`robots.txt` is honoured.** The reader follows the group that names
  `loom-source-worker`, even one that sets no rule, or the `*` group when none does.
  The longest matching `Allow` or `Disallow` decides, with `*` and a closing `$` read
  as wildcards. A page the rules disallow is neither listed nor fetched, and a sitemap
  file they disallow is not requested: a disallowed `sitemap_path` ends the turn, and
  a disallowed file of a sitemap index is left unread. A `robots.txt` that answers a
  4xx status other than 429 sets no rule; one that fails, redirects or is over its
  bound ends the turn.
- **No identity.** A request carries `User-Agent: loom-source-worker`, and no
  credential and no cookie.

### What the reader does not read

- A page the sitemap does not name. The reader follows no link, the index's included:
  the index names the source of a listed page, never a page to list.
- A page behind a sign-in. The reader sends no credential and follows no redirect to
  another origin. A profile that follows redirects on a site whose sign-in page is on
  the origin leaves its path out with `exclude_prefixes`.
- A PDF, or any other answer that is not `text/html`, or, for a Markdown source,
  `text/markdown` or `text/x-markdown`.
- A page whose `Content-Type` header names a character set other than UTF-8, US-ASCII,
  ISO-8859-1 or Windows-1252. A page whose header names none is read as UTF-8, whatever
  its `<meta charset>` says.
- A compressed sitemap file such as `sitemap.xml.gz`, a sitemap file on another origin,
  a sitemap file `robots.txt` disallows, and a sitemap index below the first. A listing
  that leaves a file unread retires nothing.

### What ends a turn and what is counted

| At the origin                                                                                             | Result                                                                                                                                                                                                                                                                                                |
| --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 429, or 503 with `Retry-After`                                                                            | The turn ends `failed` with `rate_limited`.                                                                                                                                                                                                                                                           |
| 500 from `robots.txt` or a sitemap file, another 5xx but the Markdown index's, or a connection that fails | Reading the sitemap, the turn ends `failed` with `upstream_unavailable`. Reading a page, the page is counted `failed` and the next turn, a minute later, reads again from the checkpoint before it, three times at most; three such pages in a row end the turn `failed` with `upstream_unavailable`. |
| A Markdown index that is not found or fails                                                               | The index is counted in `index_unread`, and each page's source is named by the `suffix` rule.                                                                                                                                                                                                         |
| No sitemap at `sitemap_path`                                                                              | Every turn ends `failed` with `upstream_unavailable`.                                                                                                                                                                                                                                                 |
| A `sitemap_path` that `robots.txt` disallows                                                              | Every turn ends `failed` with `protocol`.                                                                                                                                                                                                                                                             |
| A page that answers 500, a redirect the reader does not follow, or is not `text/html`                     | The page is counted in `sync.unconverted` and the turn goes on.                                                                                                                                                                                                                                       |
| A page over `max_page_bytes`                                                                              | The page is counted in `sync.unconverted_reasons.too_large`.                                                                                                                                                                                                                                          |
| A file of a sitemap index that is not found                                                               | The other files are listed, and the listing retires nothing.                                                                                                                                                                                                                                          |

A turn that failed retires no copy. It is retried from the committed checkpoint, after
six hours at the default full-listing interval.

A page whose text a required regression suite holds is counted `failed` and the turn
goes on; the source's status lists the page with its hash
([read the status](#read-the-status)).

## An upstream read through a mapping

A [read mapping](../architecture/source-mapping.md) names the calls that list an
upstream's documents and fetch one, and how each result is read. The worker runs it over
HTTP requests to the upstream's API (`http_mapped`), or over the tools of a protocol
server at the upstream's origin (`mcp_mapped`). The mapping is held in the profile, so
the profile's digest covers it: an edit of the mapping is a new digest to approve.

```json
{
  "reader": "http_mapped",
  "origin": "https://pages.example.com",
  "credential_file": "/run/loom-source-sync/credentials/pages-token",
  "mapping": {
    "version": 2,
    "link_origins": ["https://pages.example.com"],
    "limits": {
      "max_result_bytes": 200000,
      "max_text_bytes": 100000,
      "max_pages_per_turn": 8
    },
    "list": {
      "http": {
        "path": ["v1", "pages"],
        "query": { "cursor": { "$value": "cursor" } }
      },
      "result": "structured",
      "items_path": "$.data",
      "id_path": "$.id",
      "revision_path": "$.updated_at",
      "next_cursor_path": "$.next_cursor",
      "complete": true,
      "changed_since": false
    },
    "fetch": {
      "http": { "path": ["v1", "pages", { "$value": "document_id" }] },
      "result": "structured",
      "id_path": "$.id",
      "title_path": "$.title",
      "text_path": "$.body",
      "link_path": "$.url"
    },
    "removed": { "mode": "listing" }
  }
}
```

The profile lists the pages of `/v1/pages` by cursor and fetches each at
`/v1/pages/{id}`; `loom-source-sync spec-check --profile FILE` checks it
([draft and check a spec](#draft-and-check-a-spec)). An `mcp_mapped` profile names the
server's `path` at the origin as well, such as `"path": "/mcp"`, and every call of its
mapping is a tool call. Each profile's origin is `https`. In place of the
`credential_file` it may name a `credential` block
([client credentials](#client-credentials)). Its `conformance` block, when it claims
words ([qualify a profile](#qualify-a-profile)), is its own key beside `mapping`: one
inside the mapping is refused. It takes no other key.

- Every request goes to the one public address the origin's name resolved to, with the
  credential file read before it, or a token minted from
  [client credentials](#client-credentials), sent as a bearer token. No redirect is
  followed, no proxy setting is read, and a next page the upstream names on another
  origin is refused.
- A tool is called only while the server advertises it read-only under the definition
  the mapping pins: otherwise the turn ends `mapping_changed`. A `POST` goes only where
  the mapping marks it a read.
- Each call ends `call_timeout_seconds` after it starts, and each call of a turn, a
  follow-up or a page of a listing level included, waits for the turn's share of the
  upstream budget and for the mapping's `pacing`. The pacing spaces the requests that
  open an `mcp_mapped` session and list its tools as well, and each of those requests
  ends `call_timeout_seconds` after it starts. The wait for the pacing comes before a
  call's or a request's time starts.
- An answer that matches one of the mapping's `error_states` ends the turn in that
  state. `upstream_disabled` reaches a Loom server that lists it among the claim's
  `server_features`, with the mapping's `action` for the upstream's admin; any other
  server records `upstream_unavailable`. Otherwise a `401` ends the turn
  `reconnect_required` and a `429` ends it as a wait. An outage or a call past its
  deadline costs that one document at a fetch, until three in a row end the turn, and
  ends the turn at a listing. A `403`, `404` or `410` costs that one document, or ends
  the turn `protocol` when it answers a page of the listing, and a failed follow-up call
  costs its document, counted `follow_up_failed` in `sync.failed_reasons`.
- A version 2 mapping retires a copy only on a removal the
  [conformance harness](#qualify-a-profile) proved for its spec: an item its listing or
  fetch marks removed once `removal_evidence` is proven, and a copy its complete listing
  leaves unnamed once `complete_enumeration` is. Until then a marked item is not
  fetched and proves nothing.

### Client credentials

An upstream that takes OAuth client credentials is read with a token the worker mints
itself. The profile names a `credential` block in place of a `credential_file`:

```json
{
  "reader": "http_mapped",
  "origin": "https://api.example.com",
  "credential": {
    "kind": "client_secret",
    "token_url": "https://login.example.com/oauth2/token",
    "client_id": "acme-docs-reader",
    "secret_file": "/run/loom-source-sync/credentials/docs-client-secret",
    "scope": "pages.read"
  },
  "mapping": {
    "version": 2,
    "fetch": { "http": { "path": ["v1", "pages", { "$value": "document_id" }] } }
  }
}
```

The mapping is shortened as in the profile above.

| Key           | Meaning                                                                                                                                                    |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `kind`        | `client_secret`: the secret is sent as the client's Basic authorization. `private_key_jwt`: the client signs an assertion with its private key (RFC 7523). |
| `token_url`   | The token endpoint, an `https` URL with no user name.                                                                                                      |
| `client_id`   | The client's id.                                                                                                                                           |
| `secret_file` | `client_secret` only: the absolute path of the file that holds the secret.                                                                                 |
| `key_file`    | `private_key_jwt` only: the absolute path of the PEM file that holds the private key.                                                                      |
| `key_id`      | `private_key_jwt` only: the key's id, sent as the assertion's `kid`. Optional.                                                                             |
| `alg`         | `private_key_jwt` only: `RS256` (the default), `ES256` or `EdDSA`.                                                                                         |
| `audience`    | `private_key_jwt` only: the assertion's audience; the token URL when left out.                                                                             |
| `scope`       | The scope asked for. Optional.                                                                                                                             |

- The block names files and identifiers only. A secret, a password, a token or a key
  written in it is refused when the profile loads, so the profile's digest, which
  `--check` prints and Loom stores, covers no secret. Each file is a secret file, owned
  by the worker's user or root with mode `0400` or `0440`.
- The files are read again at each mint, so a rotated secret or key is used from the
  next mint on, with no restart. A token lives only in the worker's memory and is minted
  again five minutes before it expires, or a fifth of its life before then when that is
  shorter. While a token that has not expired is held, a mint has half the call's time
  left, and one that fails for now, for a wait the token endpoint asks for, an outage or
  a timeout, keeps that token in use, and the next mint is tried halfway to its expiry.
  A token endpoint that does not answer leaves the call the other half. One mint runs at
  a time, and every turn of the process shares its token.
- The token endpoint is asked as the origin is: at one public address, with no redirect
  followed and its answer read to 64 KiB. A refusal of the client (`400`, `401`) ends
  the turn `reconnect_required`, a wait it asks for `rate_limited`, an outage
  `upstream_unavailable`, and any other answer that grants no bearer token `protocol`;
  a wait or an outage while a token that has not expired is held ends nothing. No
  answer body, form field or token reaches a log line, an error or Loom.
- An origin that answers `401` is asked once more with a token minted again; a second
  `401` ends the turn `reconnect_required`. The same holds for a `credential_file` whose
  token changed in between.

### The upstream's API version

A mapping names the upstream API version it was reviewed against, and where the
upstream reports the version it serves. The version is in the mapping, so in the
profile's digest:

```json
{
  "api_version": {
    "value": "2026-01",
    "request_header": "x-api-version",
    "header": "x-api-version"
  }
}
```

- `value` is the reviewed version: letters, digits and `.`, `_`, `:`, `-`, at most 64.
  A qualification report names it.
- Exactly one place reports the served version: `header`, an answer header read on every
  HTTP answer that carries it; `path` with `binding` (`list` or `fetch`), a JSON path
  read in the first successful answer of that call in a turn, which must be read as
  JSON, where a missing value reads as none; or `"server_info": true` for an
  `mcp_mapped` profile, the version the protocol server names when its session opens.
  `request_header` asks every HTTP request for `value` in that header.
- A report of any other version ends the turn `api_version_changed` before the answer
  is read. Loom records the version the upstream reported, cut to 64 visible ASCII
  characters or `unprintable`, and blocks the source: the source list shows
  `sync.api_version_held` with the `approved` version, from the profile's stored
  qualification report, the `reported` one and when the turn ended. The source takes no
  turn until a person acts.
- To read the new version, review the mapping against it: set `value` and anything
  else that changed, and record the fixtures of its `conformance` block again at the new
  version, with their new `fixtures_sha256`, since a recorded answer that reports the
  old version fails the harness's criteria. The reviewed profile is a revision
  ([qualify and approve a revision](#qualify-and-approve-a-revision)): mount it beside
  the assigned profile, ask for its qualification with `knowledge.source.sync_now`,
  `qualify` and its `profile_digest`, and once its live report is recorded, assign the
  source with its digest. The request starts the revision's turn while the source is
  held, and the assignment is refused `revision_unqualified` until that turn reported.
  The approval carries the revision's report over and ends the hold. A plain `sync_now`
  instead runs one more turn on the assigned mapping, and a turn that ends any other way
  than `api_version_changed` drops the hold: one that reads the reviewed version again,
  and also one that fails, or reads no answer that reports a version, before it checks.
  The source then shows that turn's status.
- A Loom server that does not list `api_version_hold` among the claim's
  `server_features` is sent `mapping_changed` instead, which blocks the source too.

## A table of documents in a team's own ClickHouse

The `table` reader makes a table or a view of a ClickHouse that a team runs itself a
document source: one row is one document. The team fills the table however it likes,
from a feed, an export or a job of its own, and the reader reads it over ClickHouse's
HTTP interface. It writes nothing there, and Loom holds no credential for it: the
password stays in a file on the worker.

The example below reads the [`documents` view](../features/tracker/github-feed.md#issue-documents)
that the tracker feed keeps, so each issue of a repository becomes one searchable
document with its whole text. A profile holds to [table contract 1](#table-contract-1):
it says who reads the copies and how a document leaves the table.

### The table

| Column                                    | Type                                                                      | Holds                                                                                                                                                                                             |
| ----------------------------------------- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`                                      | `String`, 1 to 2,048 bytes                                                | The document's address within the table, or within its container. A row whose id is empty or longer is not listed and gets no copy.                                                               |
| `title`                                   | `String` or `Nullable(String)`                                            | The title. An empty one is replaced by the id.                                                                                                                                                    |
| `body`                                    | `String` or `Nullable(String)`                                            | The whole text, in the row's `body_format`.                                                                                                                                                       |
| `link`                                    | `String` or `Nullable(String)`                                            | An `https` link to the document, or `''`. Any other link, and one with a user name, a space or a backslash, is left out.                                                                          |
| `updated_at`                              | `DateTime`, or `DateTime64` to the millisecond                            | When the row was last written. The reader lists by it.                                                                                                                                            |
| `date`                                    | `DateTime` or `DateTime64(3)`, either `Nullable`; optional                | The document's own date. Without it, `updated_at`.                                                                                                                                                |
| `revision`                                | `String`, `UInt32`, `UInt64`, `Int64` or `FixedString`; optional          | What names everything the copy holds, such as a hash of the title, body, link, date, tags, links and facets: a row whose revision did not change is not read again. Without it, `updated_at`.     |
| `tags`                                    | `Array(String)`; optional                                                 | The document's tags.                                                                                                                                                                              |
| `deleted`                                 | `UInt8` or `Bool`; required with `deletion_mode: column`                  | Not 0 for a row whose document is gone.                                                                                                                                                           |
| `private`                                 | `UInt8` or `Bool`, either `Nullable`; optional                            | Not 0 for a row only a restricted audience may read; a `NULL` reads as private.                                                                                                                   |
| `fresh_until`                             | `DateTime` or `DateTime64(3)`; optional                                   | After the newest of these has passed, the rows are stale.                                                                                                                                         |
| `container`                               | `String`; optional                                                        | What splits the table into the items of its sources, such as a repository.                                                                                                                        |
| `acl_emails`, `acl_groups`, `acl_domains` | `Array(String)`; with `access: per_document`                              | The addresses, upstream groups and mail domains that may read the row's document. A blank entry is left out.                                                                                      |
| `acl_anyone`                              | `UInt8` or `Bool`; with `access: per_document`                            | Not 0 when every signed-in reader may read the row's document.                                                                                                                                    |
| `acl_checked_at`                          | `DateTime64(3)` or `Nullable(DateTime64(3))`; with `access: per_document` | When the row's access list was last read upstream.                                                                                                                                                |
| `author`                                  | `String`; optional                                                        | The document's author as a display name.                                                                                                                                                          |
| `created_at`                              | `DateTime`, `DateTime64(3)` or `Nullable(DateTime64(3))`; optional        | When the document was created upstream.                                                                                                                                                           |
| `body_format`                             | `String`, or an `Enum8` of those formats; optional                        | The row's own format: `text`, `markdown` or `html`. Without it, or when empty, the profile's `body_format`.                                                                                       |
| `links`                                   | `String`; optional                                                        | The links the document declares, as a JSON array of objects with a `relation`, a `target` and optional string `attributes` ([links and facets](#links-and-facets)).                               |
| `facets`                                  | `Map(String, Array(String))`; optional                                    | The document's facets: each field's name and its values ([links and facets](#links-and-facets)).                                                                                                  |
| `labels`                                  | `Array(String)`; optional                                                 | The namespaces whose Loom reads produced the row's document, `[]` for content from outside Loom. A source assigned `--derived true` refuses a row that sends neither this nor `derived_from_run`. |
| `derived_from_run`                        | `String`; optional                                                        | A run whose recorded reads the document derives from.                                                                                                                                             |

The left column is the profile's name for the column; the table names it as it likes.
Every write of a row must move `updated_at` forward, or the edit is listed in the past
and missed until the next full listing. On a `ReplacingMergeTree`, map `updated_at` to
the version column and set `final`.

Each listing statement orders the item's rows by `(updated_at, id)`, newest first or
oldest first, and each read finds one row by its id. A large table needs a sort key or
a projection that serves both, such as `ORDER BY (container, updated_at, id)` with a
projection ordered by `(container, id)`. Without one every statement scans the item's
rows. A listing statement that takes 30 seconds ends the turn `failed` with `timeout`
or `upstream_unavailable`; a row's read that does costs that row, and three such reads
in a row end the turn the same way
([what ends a table turn](#what-ends-a-table-turn-and-what-is-counted)). A full turn
that starts a walk first counts the item's distinct ids (`unique_id`), which reads the
id of every row of the item whatever the sort key, with `FINAL` when the profile sets
it, within the same 30 seconds. A per-document source lists in full every turn, so each
of its turns that starts a walk runs this count, and an item too large to count in that
time ends each such turn the same way.

Each column the profile maps must exist with a type the Type column names for it, and
each other column the profile's `fields` keep must exist, whatever its type, or each
turn ends `blocked` with `mapping_changed` before it reads; `table-check` names the
column and the types it admits ([check the table](#check-the-table)). A
`LowCardinality` wrapper and a time zone are read past.

Create a ClickHouse user for the reader that can only read, with `SELECT` on the one
table or view:

```sql
CREATE USER docs_reader IDENTIFIED WITH sha256_password BY '<password>' SETTINGS readonly = 2;
GRANT SELECT ON feed.documents TO docs_reader;
```

`readonly = 2` is required: the user cannot write, and it can still set the limits the
reader puts on each statement. A turn through any other session reads nothing. The user
holds read grants only: `SELECT`, `SHOW` and `dictGet`, none `WITH GRANT OPTION`, and
any role it holds is a default role that grants no more. A role that is not a default
role cannot be checked, so it is refused too.

### The table profile

```json
{
  "reader": "table",
  "contract": 1,
  "access": "namespace",
  "deletion_mode": "column",
  "origin": "https://clickhouse.example.com:8443",
  "database": "feed",
  "table": "documents",
  "user": "docs_reader",
  "password_file": "/run/loom-source-sync/credentials/clickhouse-password",
  "namespaces": ["team-docs"],
  "items": ["acme/widgets", "acme/gadgets"],
  "columns": {
    "id": "item_id",
    "title": "title",
    "body": "body",
    "link": "link",
    "updated_at": "changed_at",
    "date": "updated_at",
    "revision": "content_sha256",
    "tags": "tags",
    "deleted": "deleted",
    "private": "is_private",
    "fresh_until": "fresh_until",
    "container": "repository"
  },
  "body_format": "text"
}
```

| Key                     | Value                                                                                                                                                                                   |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `contract`              | `1`: the [table contract](#table-contract-1) the profile holds to. Required.                                                                                                            |
| `access`                | `namespace` or `per_document`: who reads the copies. Required.                                                                                                                          |
| `deletion_mode`         | `column` or `snapshot`: how a document leaves the table. Required.                                                                                                                      |
| `permission_lag_s`      | With `access: per_document` alone: the seconds a row is sent after its list was read, 60 to 604,800, and no less than the bound's floor. Required.                                      |
| `acl_columns`           | With `access: namespace` alone: `ignore` to map access columns the reader reads none of. Default `use`.                                                                                 |
| `origin`                | The HTTP interface of the ClickHouse, `https://host[:port]`. Required. A profile with a `credential_file` is refused.                                                                   |
| `database`, `table`     | The table or view to read. Required.                                                                                                                                                    |
| `final`                 | Read the table with `FINAL`. Default `false`.                                                                                                                                           |
| `user`, `password_file` | The ClickHouse user, and an absolute path to a file that holds its password: mode `0400` or `0440`, visible ASCII. Required.                                                            |
| `namespaces`            | The one namespace a source of this profile may be assigned in. Required.                                                                                                                |
| `items`                 | The values of the `container` column a source of this profile may read, 1,000 at most. Required with a `container` column, refused without one.                                         |
| `columns`               | The table's column for each name of [the table](#the-table). `id`, `title`, `link` and `updated_at` are required, and `body` unless `body_format` is `object`.                          |
| `body_format`           | `text` or `markdown`: the format of a row that names none. `object`: each row names a file in a bucket ([a manifest of bucket objects](#a-manifest-of-bucket-objects)). Default `text`. |
| `objects`               | With `body_format: object` alone, and required with it: the bucket store and what may be read there ([the objects block](#the-objects-block)).                                          |
| `allow_private`         | Copy rows marked private. Default `false`.                                                                                                                                              |
| `allow_private_address` | Ask an origin whose address is private, loopback or link-local. Default `false`.                                                                                                        |
| `page_rows`             | The rows one listing statement names, 1 to 10,000. Default 1,000.                                                                                                                       |

A database, table or column name matches `^[A-Za-z_][A-Za-z0-9_]*$`. A name outside
that pattern, an unknown key, a value outside its range and a profile that breaks the
table contract stop the process when it starts. A profile holds no SQL.

Every key is inside the digest, so the administrator who assigns a source approves the
table, the user, the namespace, the items, the contract's modes and both `allow_`
switches with it. A source is served only in the namespace `namespaces` names and for an
item `items` lists: one approved profile cannot be pointed at another namespace or
another container.

Print the digest as in step 1, then assign one source for each container, with the
container's value as its one item and `--changed-since`, so that it is due every
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`:

```bash
loom knowledge source assign --namespace team-docs --name widgets-issues \
  --worker-subject sa:docs-sync --reader table --ref feed --generation 1 \
  --profile-digest <the digest> --selection listed --item acme/widgets --changed-since
```

A profile without a `container` column has one item, `*`: the whole table.

To copy a change at once, call `knowledge.source.sync_now` from the job that fills the
table, after each run. For the tracker feed that is after each `loom tracker-feed sync`.

### Table contract 1

A table profile declares `contract: 1` and two modes. Each mode is inside the digest, so
the administrator who approves the profile approves them too.

**Who reads the copies (`access`).**

- `namespace`: every reader of the source's namespace reads every copy. The profile maps
  no access column, or sets `acl_columns: ignore`, and then no statement reads one.
- `per_document`: each row says who reads its copy, in `acl_emails`, `acl_groups`,
  `acl_domains` and `acl_anyone`, and when that list was read upstream, in
  `acl_checked_at`. The profile maps all five and sets `permission_lag_s`. Such a source
  is assigned with `--access mirrored`, and its copies are kept in the namespace's
  mirror and shown to the readers each list admits
  ([access lists on worker uploads](../architecture/access-lists.md)). A deployment
  with `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` off refuses a new mirrored assignment
  with 422 `BAD_CONFIG`, `reason: mirrored_sources_off`.
  `loom-source-sync qualify` reads such a profile as a mirrored source too.

A row is sent with its list while the list is no older than the lag: the bound the
assignment trusts a list for (`--permission-lag-bound-s`, by default
`LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`), which may not be longer than the profile's
`permission_lag_s`, or `permission_lag_s` from a server that names no bound. The server
refuses a bound shorter than twice `LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`, which
a dry run of `loom knowledge source assign` prints as `permission_lag_bound_min_s`, so
`permission_lag_s` is at least that floor, and the assignment's bound lies between the
floor and `permission_lag_s`. A profile with a shorter lag is served by no assignment:
each of its turns ends `blocked` with `tool_not_allowed`. A row the turn reads whose
`acl_checked_at` is `NULL`, or whose access columns hold another type, is counted
`access_missing`; one whose list is older than the lag is counted `acl_stale`. A
namespace admin's source list shows both as `access_missing`, the documents not stored
for want of a usable list. Nothing of either row is sent: its copy keeps the list it
holds, which the server stops serving once that list passes its bound, and the source
list then counts that copy in `access_stale` too. Such a stale row that has a copy is in
both counts at once, since its copy's list is no newer than the row's. Empty lists with
`acl_anyone` 0 are a list that admits nobody: such a row is sent, and its copy loses its
earlier readers at once. A row's revision carries its `acl_checked_at`, so a row whose
list alone was read again is read and sent with the new list at the next turn, and a row
whose copy holds its revision is not read again: that copy has the newest list the table
holds, and once that list passes the bound only `access_stale` counts it. The job that
fills the table therefore reads each row's list again, and moves its `acl_checked_at`,
well within the lag.

A server of an older build than the worker drops the `acl_stale` count: it shows a
stale row in no count, and a full turn after a change of the profile's `fields` can
clear `sync.profile_changed` while a stale row's copy still holds what the earlier field
profile let through. No reader is shown that copy, as its list is past the bound too.
Upgrade the server before you change a per-document profile's `fields`.

**How a document leaves the table (`deletion_mode`).**

- `column`: the table marks each row whose document is gone, in the `deleted` column,
  which the profile maps. A row the table no longer holds keeps its copy, so a feed may
  drop old rows. Only a row marked deleted or marked private loses its copy. The copy of
  a dropped row stays as it was made: after a change of the profile's `fields`, such
  copies keep what the earlier field profile let through, and the source's
  `sync.profile_changed` stays true while one is left. Write those rows back marked
  deleted to retire their copies, and the next full listing that names every copy the
  source holds clears the mark. Or remove the source and assign it again, which retires
  every copy and copies the rows the table holds anew.
- `snapshot`: the table holds every document of the item. A row the table no longer
  holds loses its copy at the end of a full listing that read the item whole, under the
  share guard: a turn that would retire more than a tenth of a source of 20 copies or
  more retires none of them until a person accepts the loss
  ([a held retirement](#a-held-retirement)). The listing counts the item's rows with its
  first page and again after its last; when the two counts and the rows it named differ,
  as when a feed writes during the listing, the turn retires nothing by absence and the
  worker's log has the line `table snapshot changed during its listing`. A count the
  table's ClickHouse does not answer in time, fails, or answers with no number, ends the
  listing incomplete in the same way, with the line `table row count unread`. Two rows
  of one id, as a `ReplacingMergeTree` holds before a merge unless the profile sets
  `final`, end each full listing with `protocol` before it starts (`unique_id`).

A profile that breaks the contract stops the worker at start, `--check` included, with
`invalid reader profile <file>: <rule> (<code>)`. `loom-source-sync spec-check --profile`
names the same code.

| Code                     | Rule                                                                                |
| ------------------------ | ----------------------------------------------------------------------------------- |
| `contract_missing`       | The profile has no `contract`.                                                      |
| `access_mode_missing`    | The profile has no `access`.                                                        |
| `deletion_mode_missing`  | The profile has no `deletion_mode`.                                                 |
| `deletion_mode_both`     | `deletion_mode` names both modes.                                                   |
| `deletion_mode_reserved` | `deletion_mode` is `feed`, which no reader of this release serves.                  |
| `namespaces_not_one`     | `namespaces` names more or fewer than one namespace.                                |
| `deleted_column_missing` | `deletion_mode: column` without a `deleted` column.                                 |
| `acl_columns_missing`    | `access: per_document` without each of the five access columns.                     |
| `permission_lag_missing` | `access: per_document` without `permission_lag_s`.                                  |
| `acl_columns_present`    | `access: namespace` with an access column mapped, unless `acl_columns` is `ignore`. |
| `acl_columns_ignored`    | `access: per_document` with `acl_columns: ignore`.                                  |
| `permission_lag_present` | `access: namespace` with `permission_lag_s`.                                        |

A profile written before the contract is refused with `contract_missing`. Add
`contract: 1`, `access` and `deletion_mode`, keep one namespace in `namespaces`, print
the new digest with `--check`, and assign the source again with it: `loom knowledge
source assign` with the same name and the new `--profile-digest`. The source keeps its
id and its copies. Choose `column` for a table that marks its deletions and may drop
rows, and `snapshot` only for a table that holds every document.

### Check the table

Before an administrator approves a profile, run every check of the contract against its
table from the worker's host:

```bash
loom-source-sync table-check --profile /etc/loom-source-sync/profiles/widgets.json
```

It reads the profile as the worker does, connects with the profile's user and password
file, and prints one line a check:

```text
PASS profile: table contract 1, access per_document, deletion_mode snapshot, permission_lag_s 3600
PASS connect: clickhouse.example.com answers
PASS readonly: the session's readonly is 2
PASS grants: the user and its roles hold read grants only
FAIL columns: acl_checked_at (acl_checked_at) is String; admitted: Nullable(DateTime64(3)), DateTime64(3)
PASS access_columns: each row carries its own access list
PASS clock: the newest updated_at is within 300 s of the table server's clock
PASS unique_id: no id repeats among 1200 rows
PASS snapshot_count: the listing's count and count() agree: 1200
INFO access_freshness: 3 rows have no check time and 0 are past 3600 s; they are served to nobody
table-check: 8 passed, 1 failed
```

| Check              | Passes when                                                                                                                                                                        |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `profile`          | The profile loads and holds to the contract.                                                                                                                                       |
| `connect`          | The origin answers with the profile's user and password.                                                                                                                           |
| `readonly`         | The session's `readonly` setting is 2.                                                                                                                                             |
| `grants`           | `SHOW GRANTS`, `SHOW GRANTS FINAL` and the enabled roles show read grants only.                                                                                                    |
| `columns`          | Each mapped column except an object column is listed to the user (it exists and the user may select it) with an admitted type, as is each column `fields` keep, whatever its type. |
| `object_columns`   | With `body_format: object`: each object column the profile maps is listed to the user with an admitted type ([a manifest of bucket objects](#a-manifest-of-bucket-objects)).       |
| `access_columns`   | A namespace profile's table has no access column, or the profile sets `acl_columns: ignore`.                                                                                       |
| `clock`            | No row a listing names has an `updated_at` more than 300 seconds ahead of the table server's clock, so a listing by time names every row.                                          |
| `unique_id`        | No two rows of the item that a listing names, by an id of 1 to 2,048 bytes, share an id, as the table is read (with `FINAL` when the profile sets it).                             |
| `snapshot_count`   | With `deletion_mode: snapshot`: the count a listing reads with its first page is the item's `count()`.                                                                             |
| `access_freshness` | With `access: per_document`: never fails; says how many rows have no `acl_checked_at` or one older than `permission_lag_s`.                                                        |
| `object_endpoint`  | With `body_format: object`: each host the objects are read at resolves to an address the `objects` block allows, and the credential file reads.                                    |
| `object_rows`      | With `body_format: object`: each sampled row matches the object it names ([a manifest of bucket objects](#a-manifest-of-bucket-objects)).                                          |

A failed `profile`, `connect`, `readonly` or `grants` check runs no further one, and a
failed `object_endpoint` runs no `object_rows`. A table with a `container` column is
checked for one item: `--item`, or the profile's first. No line holds a row's value but
the id of a row `object_rows` failed, a user's name or a credential. `table-check` exits
0 when no check fails, 1 when one does, and 2 when the profile file cannot be read or
`--item` is not one of the profile's items.

Each turn runs the checks from `connect` to `clock` before its first read, and a full
turn that starts a walk runs `unique_id` before it. A per-document source lists in full
every turn, so each of its turns that starts a walk runs that check. The
last commit of each turn reports the profile's contract and what the checks found. The
source's Contract section shows the contract to the namespace's admin, with the failed
check and its finding.

### Links and facets

A table may give each row the links its document declares and its facets, in the
`links` and `facets` columns. A link names a `relation`, a `target`, the address it
points at, such as a web address, and optional string `attributes`, within the largest
bounds the relation registry takes: a relation of up to 64 characters, a target of up to
2,048, and up to 64 attributes, each named in up to 64 characters with a value of up to
2,048. An upload keeps at most 200 links and 32 facet fields of 50 values each, within
64 KiB of links and 16 KiB of facets; the copy's document row holds them with its
metadata. A link without a relation or a target, a link holding `NaN`, `Infinity` or an
escaped half of a surrogate pair, a value that is no string, text past its bound, an entry
past the copy's size and a `links` value that is not a JSON array are left out, and each
is counted: `links_invalid` and `facets_invalid` in the turn's counts. The row is still
uploaded with what was kept. A revision must change when a row's links or facets do, or
the change is not read until the revision changes.

The copy's links and facets take effect under the source's
[profile](source-profiles.md), which a namespace admin sets on an assigned source with
`knowledge.source.update` and `profile` alone. Until one is set, a copy derives no link
and no facet. Once one is, its field, extractor, facet and block rules read the copy
too, as they read any source's item. The put stores the text it was sent, so the profile
of an assigned source refuses strip rules and extractors with a key output
(`worker_source_rule`). Under one with `link_edges` on, each declared link is a
`declared` link from the copy, asserted as `field:links`, checked against the
namespace's relation registry: an unknown relation, an attribute of another type or a
target that is no address is not stored. A trust entry with `rule: entry` and
`field: links` makes them strong where the relation's class lets it. A facet field is
read by the profile's facet rule of the same id, which types its values; a value the
type cannot read, and each value of a field no rule's id names, is not stored. A copy
takes a new profile when it is next written, once its row's revision changes: no
backfill derives the source's copies again.

What the derive did not store is counted on the copy's derivation record, where a value
of a field no rule names is `facet:undeclared`, and in the answer to its put. The turn
adds those answers to its counts, and the source's row shows them as the last turn's:
`links_refused`, by reason; `links_invalid`, beside the links the upload left out, with
the links the derive held back, for a target that holds a contact, a person while
`person_edges` is off or an entry that names no link; `links_capped`, the links past the
copy's link cap; and `facets_dropped`, beside the facet values the upload left out. A
source whose copies are in a mirror shows none of them.

A server of the release before this one stores neither: a put names `links` and `facets`
among its ignored fields, a batch drops them from each entry, and the copy is uploaded
without them. A copy stored by such a server keeps no links or facets until the worker
uploads its row again, as it does once the row's revision changes.

### What a table turn does

- **It checks the session.** The reader reads the password file, resolves the origin's
  name, and runs the contract's checks from `connect` to `clock`
  ([check the table](#check-the-table)). The first that fails ends the turn. A full
  listing first checks that no two rows it would name share an id.
- **It checks the table's freshness.** With a `fresh_until` column, the turn ends when
  the newest value among the item's rows has passed, by the clock of the table's
  ClickHouse. What fills the table has stopped, so the rows prove nothing about the
  documents now: nothing is listed and no copy is retired. The worker's log has the
  line `table source is stale` with the source and that newest value. An item with no
  row is not stale.
- **It walks the table newest first.** A full listing walks the rows from the newest
  `updated_at` down to 1970, `page_rows` a statement, so a first import makes the newest
  documents searchable first; a row whose `updated_at` is before 1970 is never listed. A
  walk that a turn's end or a failure cut goes on from its checkpoint, which holds times
  and ids and no text.
- **It lists what changed.** A turn also lists, oldest first, the rows written since the
  walk began: from the walk's newest row on, and later from 60 seconds before the newest
  row a listing named, so a row written slightly out of order is not missed. A turn that
  goes on with a walk lists these first, so a row edited while a walk of many turns runs
  is listed at its new revision by the next turn, even when the walk had not reached it
  yet.
- **It reads what changed.** A row whose copy has the row's revision is not read. Any
  other row is read by its id, with the container's value again, and uploaded with its
  title, link, date and tags, and with its author and creation time to a server that
  stores them. An `html` row is uploaded as Markdown, and `sync.dropped_elements`
  counts what its conversion left out
  ([HTML conversion](../architecture/source-mapping.md#html-conversion)); a `text` or
  `markdown` row is uploaded as it is. A per-document row is uploaded with its list, or
  not at all.
- **It retires what the table marks.** A row marked deleted is reported gone and its
  copy is retired. So is a row marked private, unless the profile sets `allow_private`:
  it is never read, it is not counted as a failure, and the copy of a row that turned
  private is retired by the turn that lists it.
- **A snapshot table retires what it no longer holds.** With `deletion_mode: snapshot`,
  a row that is no longer in the table loses its copy when a walk that one turn read
  from the newest row to the oldest, and then the rows written while it ran, no longer
  names it, and the table, asked by id, holds no row of it that the source may read. A
  walk that took more than one turn retires nothing by absence, and neither does one
  whose listing of the rows written while it ran took the next turn, so a table too
  large for both in one turn must mark its deleted rows and use `deletion_mode: column`.
  With `column`, no copy is retired by absence, and the next turn clears a retirement
  the share guard held for the source, as one held while its profile was `snapshot`.
- **It asks the table about each copy a walk did not name.** Before a snapshot table's
  turn retires any, it asks the table which of those ids a row of the item that the
  source may read still holds, up to 500 short ids a statement and fewer long ones. A
  deletion that needs more statements than the rest of the turn allows retires nothing:
  the turn ends with `sync.cut_reason` `absence_check`, and the next full turn walks and
  asks again from the first id. Its copies stay until the table marks those rows deleted
  or a turn gets more time (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`).

A tag of a row is left out of the upload when it is over 64 characters, starts with
`source:`, `source-id:` or `source-kind:` in any case, or comes after the row's 32nd
tag. The row is uploaded with its other tags, and the worker's log counts what was
left out in the line `table source left out tags`.

### The table reader's rules

A test in `source_worker/tests/test_table_reader.py` fails for each of these when it
does not hold.

- **One origin, one address a turn.** Every statement goes to the profile's origin. Its
  name is resolved once a turn, every statement of the turn goes to that address, the
  certificate is verified for the origin's name, and no redirect is followed. An origin
  with a private, loopback or link-local address is not asked unless the profile sets
  `allow_private_address`.
- **Encrypted, except on this machine.** The origin is `https`. An `http` origin is
  admitted only when it is written with a loopback address, and it needs
  `allow_private_address` as any loopback address does.
- **Read-only.** Every statement is a `SELECT` that the reader builds from the
  profile's names. The session is refused unless its `readonly` setting is 2.
- **Values are parameters.** An id, an item and a cursor are sent as query parameters
  that the ClickHouse server parses by their declared type. None is written into a
  statement.
- **Bounded statements.** Each statement that reads the table runs 30 seconds at most
  and answers 64 MiB at most, with overflow mode `throw`. A body over 4,000,000 bytes
  is not read into the worker.
- **The password stays in its file.** It is read at each turn, so replacing the file
  rotates it without a restart, and it is sent in a header, never in a URL.

### What ends a table turn and what is counted

| At the table's ClickHouse                                                                                                                                                                                                             | Result                                                                                                                                                                                                                                                                                                  |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The source's namespace or item is not in the profile                                                                                                                                                                                  | The turn ends `blocked` with `tool_not_allowed`, before any request. Assign it on a profile that names them.                                                                                                                                                                                            |
| The profile's `access` is `per_document` and the source is not mirrored, the source is mirrored and the profile's `access` is `namespace`, or the source's bound is longer than `permission_lag_s`                                    | The turn ends `blocked` with `tool_not_allowed`, before any request, and the worker's log names both sides.                                                                                                                                                                                             |
| A session whose `readonly` setting is not 2                                                                                                                                                                                           | The turn ends `blocked` with `tool_not_allowed`. Set `readonly = 2` on the user, then run `sync_now`.                                                                                                                                                                                                   |
| A user or role that holds more than read grants, or a namespace profile's table that has access columns                                                                                                                               | The turn ends `blocked` with `tool_not_allowed`, and the Contract section names the grant or the columns.                                                                                                                                                                                               |
| A mapped column that is missing, not granted to the user or of a type the reader does not admit, such as an `updated_at` finer than a millisecond, or a column the profile's `fields` keep that is missing or not granted to the user | The turn ends `blocked` with `mapping_changed` before any row is read, and the Contract section names the column.                                                                                                                                                                                       |
| A row a listing names whose `updated_at` is more than 300 seconds ahead of the table server's clock, or two such rows of one id at a full listing                                                                                     | The turn ends `failed` with `protocol`, before any row is read.                                                                                                                                                                                                                                         |
| A password file that cannot be read                                                                                                                                                                                                   | The turn ends `needs_reconnect`.                                                                                                                                                                                                                                                                        |
| 429, or 503 with `Retry-After`                                                                                                                                                                                                        | The turn ends `failed` with `rate_limited`.                                                                                                                                                                                                                                                             |
| A private address the profile does not allow                                                                                                                                                                                          | The turn ends `failed` with `upstream_unavailable`.                                                                                                                                                                                                                                                     |
| A connection that fails, any other status that is not 200, an answer that was cut or that an exception ended                                                                                                                          | At a listing statement, the turn ends `failed` with `upstream_unavailable`. At a row's read, the row is counted `failed` and the next turn, a minute later, reads again from the checkpoint before it, three times at most; three such rows in a row end the turn `failed` with `upstream_unavailable`. |
| A stale table                                                                                                                                                                                                                         | The turn ends `failed` with `upstream_unavailable`, and no copy is retired.                                                                                                                                                                                                                             |
| A wrong password                                                                                                                                                                                                                      | ClickHouse answers an exception: the turn ends `failed` with `upstream_unavailable` at its first statement.                                                                                                                                                                                             |
| A user without `SELECT` on the table                                                                                                                                                                                                  | `system.columns` shows the user none of the table's columns, so the turn ends `blocked` with `mapping_changed` before any row is read, and the Contract section says that none of the mapped columns is visible.                                                                                        |
| A row whose body is over 4,000,000 bytes                                                                                                                                                                                              | The row is counted in `sync.unconverted_reasons.too_large`, and the turn goes on.                                                                                                                                                                                                                       |
| A row whose body is `NULL`                                                                                                                                                                                                            | The row is counted in `sync.unconverted`, and the turn goes on.                                                                                                                                                                                                                                         |
| A row whose title, link, date or revision is `NULL`                                                                                                                                                                                   | The row is imported without that value.                                                                                                                                                                                                                                                                 |
| A per-document row whose list is `NULL` or of another type                                                                                                                                                                            | The row is counted `access_missing`, nothing of it is sent, and the turn goes on.                                                                                                                                                                                                                       |
| A per-document row read with a list older than the lag                                                                                                                                                                                | The row is counted `acl_stale`, nothing of it is sent, and the turn goes on.                                                                                                                                                                                                                            |
| A row whose `body_format` is not `text`, `markdown` or `html`                                                                                                                                                                         | The row is counted in `sync.unconverted`, the worker's log names the format's length once a turn, and the turn goes on.                                                                                                                                                                                 |
| A row whose `labels` is not an array of strings                                                                                                                                                                                       | The row is not sent, and the turn goes on.                                                                                                                                                                                                                                                              |
| A row of a source assigned `--derived true` that sends neither `labels` nor `derived_from_run`                                                                                                                                        | The row is refused `derivation_required` and not stored, and the turn goes on.                                                                                                                                                                                                                          |
| An `html` row whose Markdown is over 4,000,000 bytes                                                                                                                                                                                  | The row is counted in `sync.unconverted_reasons.too_large`, and the turn goes on.                                                                                                                                                                                                                       |
| A snapshot table whose rows changed while it was listed                                                                                                                                                                               | The turn retires nothing by absence, and the next full listing reads the table again.                                                                                                                                                                                                                   |
| A link or a facet value that is malformed or past its bound                                                                                                                                                                           | It is left out and counted `links_invalid` or `facets_invalid`, and the row is uploaded with the rest.                                                                                                                                                                                                  |

A turn that failed retires no copy and is retried from the committed checkpoint.

### A manifest of bucket objects

With `body_format: object`, each row of the table names a file in an S3-compatible
bucket, such as a recording, a PDF or a slide deck, instead of holding a text. The worker
reads the file with a credential only it holds and uploads it to Loom under its turn's
claim, and Loom extracts the copy's text from it, or transcribes an audio or video file.
The row still gives the copy its title, link, dates, tags and access list. Loom never
contacts the bucket and never receives the credential.

A profile of objects maps these columns in place of `body`, and maps no `body_format`,
`links` or `facets` column and no `fields`. Each must have a type its row names, as the
columns of [the table](#the-table) must, or each turn ends `blocked` with
`mapping_changed` before it reads; `table-check` names the column and the types it admits
under `object_columns`:

| Column           | Type                                                       | Holds                                                                                                                                                |
| ---------------- | ---------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `object_uri`     | `String` or `Nullable(String)`                             | `s3://<bucket>/<key>`. The key is 1 to 1,024 bytes; one with an empty, `.` or `..` segment, a backslash or a control character is refused. Required. |
| `media_type`     | `String` or `Nullable(String)`                             | The file's media type, such as `audio/mp4` or `application/pdf`. Required.                                                                           |
| `size_bytes`     | `UInt32` or `UInt64`, either `Nullable`                    | The file's size, 1 byte to 2 TiB. Required.                                                                                                          |
| `content_sha256` | `String`, `Nullable(String)` or `FixedString(64)`          | The file's SHA-256 as 64 hex digits, in either case. Required.                                                                                       |
| `recording_link` | `String` or `Nullable(String)`; optional                   | An `https` link to the recording where people play it.                                                                                               |
| `started_at`     | `DateTime` or `DateTime64(3)`, either `Nullable`; optional | When the recording started.                                                                                                                          |
| `participants`   | `String` or `Nullable(String)`; optional                   | A JSON array of at most 1,000 objects `{"name": "...", "email": "..."}`, `email` optional, in 1,000,000 bytes at most.                               |

The copy's file name is the key's last segment. Without a `revision` column a row is
revised by its `content_sha256`, so a row whose file did not change is not read again; a
`revision` column must change whenever the file does. Without a `revision` column, a
change to a row's title, link, dates or tags reaches its copy only when the file
changes: map a `revision` that changes with those columns as well as with the file if
such changes should reach the copy. A row whose object column is `NULL` or out of its
bounds is counted `failed`, nothing of it is sent, and the turn goes on.

```json
{
  "reader": "table",
  "contract": 1,
  "access": "namespace",
  "deletion_mode": "column",
  "origin": "https://clickhouse.example.com:8443",
  "database": "media",
  "table": "recordings",
  "user": "media_reader",
  "password_file": "/run/loom-source-sync/credentials/clickhouse-password",
  "namespaces": ["team-media"],
  "columns": {
    "id": "recording_id",
    "title": "title",
    "link": "page_link",
    "updated_at": "changed_at",
    "deleted": "deleted",
    "object_uri": "object_uri",
    "media_type": "media_type",
    "size_bytes": "size_bytes",
    "content_sha256": "sha256",
    "started_at": "started_at",
    "participants": "participants"
  },
  "body_format": "object",
  "objects": {
    "endpoint": "https://objects.example.com",
    "region": "region-1",
    "addressing": "path",
    "buckets": [{ "bucket": "acme-recordings", "prefixes": ["calls/", "talks/"] }],
    "credential_file": "/run/loom-source-sync/credentials/bucket.json"
  }
}
```

#### The objects block

| Key                     | Value                                                                                                                                                                                                                      |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `endpoint`              | The store's `https://host[:port]`, or `http://address[:port]` at a loopback address with `allow_private_address`. Required.                                                                                                |
| `region`                | The region the store's signatures name. Required.                                                                                                                                                                          |
| `addressing`            | `path` (`https://endpoint/bucket/key`) or `virtual` (`https://bucket.endpoint/key`, which needs an endpoint named by a host name and bucket names without a dot). Default `path`.                                          |
| `buckets`               | 1 to 64 buckets, each `{"bucket": "...", "prefixes": [...]}` with 1 to 100 key prefixes. A row's object is read only from a listed bucket and under one of its prefixes; the prefix `""` reads the whole bucket. Required. |
| `credential_file`       | An absolute path to the bucket's credential file. Required.                                                                                                                                                                |
| `allow_private_address` | Ask an endpoint whose address is private, loopback or link-local. Default `false`.                                                                                                                                         |

The block is inside the profile's digest, so the administrator who approves the profile
approves the endpoint, the buckets, the prefixes and the credential's path. A prefix with
a `..` segment, a backslash or a control character, a bucket named twice and an endpoint
that breaks these rules stop the process when it starts, as any key of the profile does.

The credential file is a JSON object under the rules of the token file: a regular file
owned by root or the worker's user, mode `0400` or `0440`.

```json
{ "access_key_id": "<key id>", "secret_access_key": "<secret>" }
```

A temporary credential adds `session_token`. The worker reads the file at each turn, and
again when the bucket refuses the credential it read (below), so replacing it rotates the
key without a restart, a token that expires during a turn included. Its contents enter
no log line and no digest. A file that cannot be read, or that holds another key, ends
the turn `needs_reconnect`.

Give the credential read access and nothing else: `GET` on the objects under the
profile's prefixes, and list permission on each bucket. Without list permission a store
answers a missing object with 403 instead of 404, and the row is counted `object_refused`
instead of `object_missing`.

#### What an object turn does

- **It lists and reads rows as any table turn does.** A row whose copy has the row's
  revision is not read, and the bucket is not asked.
- **It checks the row before any request.** An object outside the profile's buckets and
  prefixes is never asked for.
- **It asks Loom whether the file is needed.** The first put names the file's name,
  media type, size and SHA-256 and carries no bytes. Loom answers `unchanged` for a copy
  read from the same bytes (`stored` when only its title or tags changed: the copy is
  written again under them without the file), `queued` while the file waits for its
  transcription, `no_extractor`, `too_large` or `over_cap` for a file it does not take,
  or `upload_required`.
- **Only `upload_required` reads the object.** One signed `GET` reads it, and the worker
  passes it to Loom 1 MiB at a time without holding it whole. The bytes are checked
  against the row's size and SHA-256 as they pass, and the last chunk is held back when
  the SHA-256 differs, so Loom stores nothing of a file that is not the row's. A second
  put names the upload, and Loom extracts the text in that call or queues the
  transcription.
- **Only a stored copy, or a file sent to its transcription, spends one of the turn's
  uploads** (`documents_per_turn`). The next turn sends neither again: a copy at its
  revision is not put, and Loom answers `queued` for a file waiting for its
  transcription without asking for it. A file that wrote nothing, such as one missing
  from its bucket or answered `unchanged`, costs only the turn's time, so files that
  fail at every turn never keep it from the rows after them.
- **It reads a file only when the turn has time for it.** The time is the file's size at
  4 MiB a second, plus two minutes, which the put after the upload keeps. With less
  left, a turn that read another row of the same page before this one commits its place
  right before this row and ends `partial` before the read, so the next turn starts at
  the row. A turn that read no row of the page before it passes the file, so a table
  written to between turns cannot stall the listing at it: it counts the file
  `too_large`, although a turn with nothing to read first could carry it, commits its
  place past that row and goes on, and the row is read again when a listing next names
  it. A turn passes at most one file of the walk and one of the listing of what
  changed, for this or another reason, and ends `partial` at the next one of the same
  listing it has no time for. A file larger than any turn can carry is counted
  `too_large` and passed. A read slower than 4 MiB a second that is still going two
  minutes before the turn's end is cut there, Loom stores nothing of it, and the turn
  treats the file as one it had no time for.
- **It retires a copy by its row.** A row marked deleted loses its copy, and with
  `deletion_mode: snapshot` so does a row the table no longer holds. An object missing
  from its bucket never retires a copy.

The worker asks the endpoint alone. The host it asks is the endpoint's, or with
`virtual` addressing each bucket's own (`<bucket>.<endpoint host>`), which may resolve
to other addresses than the endpoint's name. Each host is resolved once a turn, every
request of the turn to it goes to that address, the certificate is verified for its
name, no redirect is followed and no proxy setting is read. A worker whose egress is
restricted must reach the address range of each host it asks, such as through the
chart's
[`sync.network.httpsCidrs`](../../source_worker/chart/README.md#the-sync-deployment).

A server that does not take a worker's files sends no `originals` in its claim answer:
each object row is counted `withheld_n1`, and nothing of it is sent.

#### What an object turn counts

Each turn counts the object rows it read by media type, in `sync.objects_audio`,
`sync.objects_video` and `sync.objects_document`, whatever came of their files. Three
kinds of row are in none of them: a row whose copy was current, which is not read; a row
refused as it is read, outside the profile's buckets (`object_outside`), with a broken
object column (`failed`) or without an access list the turn can send; and a row withheld
from the server (`withheld_n1`). The Sources page shows them as
`Objects: 3 audio, 12 documents`, and the rows their object kept out as
`Failed objects: <n>`, with each reason in the counts line's tip. Each count below is a
reason of `sync.unconverted_reasons`, except a file waiting for its transcription.

| In the bucket or the row                                                                                                                | Result                                                                                                                                                                                                                                                                                              |
| --------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| An object outside the profile's buckets and prefixes                                                                                    | Counted `object_outside` with no request to the bucket; the copy stays as it is.                                                                                                                                                                                                                    |
| An object the bucket does not hold (404, such as `NoSuchKey`)                                                                           | Counted `object_missing`; the copy stays and nothing is retired. The row is read again when a listing next names it, at the next full listing at the latest.                                                                                                                                        |
| A bucket the store does not hold (404 `NoSuchBucket`)                                                                                   | As a connection that fails, below. Fix the profile's `buckets` or create the bucket.                                                                                                                                                                                                                |
| An object the bucket refuses: 401, 403 or another 4xx answer but 404, 408 and 429, such as `AccessDenied`                               | Counted `object_refused`; the copy stays. Check the bucket policy, and whether the object is encrypted under a key the request must send.                                                                                                                                                           |
| An object whose size or SHA-256 differs from its row, by the worker's or Loom's check, or one served encoded                            | Counted `object_mismatch`, and the file is not put. An object the bucket serves under a content encoding such as `gzip` is not the row's file.                                                                                                                                                      |
| A file no extractor or transcriber of the deployment reads                                                                              | Counted `no_extractor`, and the object is not read.                                                                                                                                                                                                                                                 |
| A file whose extraction or transcription failed                                                                                         | Counted `extraction_failed`. A document is read again at each listing that names its row; an audio or video file only when Loom would transcribe it again.                                                                                                                                          |
| An audio or video file waiting for transcription                                                                                        | Counted in `sync.pending_transcription`, and not read again while it waits.                                                                                                                                                                                                                         |
| The upload was gone before its put                                                                                                      | Counted `failed`.                                                                                                                                                                                                                                                                                   |
| Loom answers `OVERLOADED` to the file's put or upload, or `extractor_unavailable` to a put of it (below)                                | The turn ends `failed` with `internal` at that row, and the cursor stays before it: the next turn, after its wait, lists the row again and the rows after it.                                                                                                                                       |
| `extractor_unavailable` to the put naming the upload, before the turn read another row of its page or passed a file of the same listing | Counted `failed`; the turn commits its place past the row and goes on. A later row answered so ends the turn `internal`, with its place right before that row.                                                                                                                                      |
| 429, or 503 with `Retry-After`                                                                                                          | The turn ends `failed` with `rate_limited`.                                                                                                                                                                                                                                                         |
| A connection that fails, a private address the block does not allow, a redirect, 408, 5xx or another status not 200                     | The row is counted `failed` under `upstream_unavailable`, or `timeout` for a request that stalls past its own timeout, and the next turn, a minute later, reads again from the checkpoint before it, three times at most; three such reads in a row end the turn `failed` with the last one's code. |
| A credential file that cannot be read                                                                                                   | The turn ends `needs_reconnect`.                                                                                                                                                                                                                                                                    |
| A refusal whose error code is the credential's, the signature's or the clock's (below)                                                  | The turn ends `needs_reconnect` at that row, and the cursor stays before it.                                                                                                                                                                                                                        |
| `SignatureDoesNotMatch` for one object alone (below)                                                                                    | Counted `object_refused`; the copy stays.                                                                                                                                                                                                                                                           |

Loom answers `OVERLOADED` while it is busy or in a rollout, and `extractor_unavailable`
when no extractor answered: it is busy or unreachable, or did not finish the file. A
file the extractor never finishes is answered so at each turn, and would hold every turn
at its row. So when the put naming a file's upload is answered `extractor_unavailable`,
a turn that read another row of the same page before it commits its place right before
the row and ends `internal`, so the next turn starts at the row. A turn that read no row
of the page before it would only meet the row again at the next turn: it passes the row.
A turn passes at most one row of the walk and one of the listing of what changed, for
this or another reason, and ends at the next row of the same listing it gives up, as at
every row while no extractor answers. A passed row is read again when a listing next
names it, at the next full listing at the latest.

A store refuses every request the credential signs, not one object, with the error codes
`InvalidAccessKeyId`, `SignatureDoesNotMatch` (a wrong secret), `ExpiredToken`,
`InvalidToken` and `TokenRefreshRequired` (a session token to replace),
`AuthorizationHeaderMalformed` (a `region` other than the store's) and
`RequestTimeTooSkewed` (a worker clock too far from the store's). The worker reads the
code from the first 4 KiB of the answer and reads the credential file again: a file
replaced since the turn read it signs the row's read once more. Otherwise, or when the
new credential is refused too, the turn ends before the row: fix the credential file,
the profile or the clock, then run `knowledge.source.sync_now`. A store that answers
these with a bare 403 instead makes every row count `object_refused`, and the cursor
passes a refused row, so an incremental listing names it again only when the row
changes. Once the cause is fixed, `knowledge.source.sync_now` with `full` sends every
refused row again, as the next full listing does.

A store that writes some character of a key otherwise than the worker in the signed path
answers `SignatureDoesNotMatch` for that object alone. Once the store has taken a read
the credential signed during the turn, by serving it or by refusing it with a code other
than those above, such as `NoSuchKey` or `AccessDenied`, the code counts the row
`object_refused`. Before that, a key with a character other than letters, digits, `.`,
`_`, `-` and `/` is handled as a file the turn has no time for: a turn that would pass
such a file counts it `object_refused`, commits its place past the row and goes on.
Otherwise the turn commits its place right before the row and ends `needs_reconnect`,
and the next turn starts at the row.

A turn commits no place inside a page where a row failed with `timeout` or
`upstream_unavailable` while Loom lets the turn keep its cursor on that page: the place
would pass the failed row too. At any of these rows the turn then ends `partial` with
its cursor kept, whatever stopped it at the row, so Loom starts the next turn after its
short wait for a kept cursor. The first turn that Loom no longer lets keep it commits
its place right before the row and ends as above.

#### Check a manifest against its objects

For a profile of objects, [`table-check`](#check-the-table) checks the objects too.
`object_columns` runs beside the table's `columns` check and passes when each object
column the profile maps, the optional `recording_link`, `started_at` and `participants`
included, has a type the [columns table](#a-manifest-of-bucket-objects) names for it,
such as an unsigned integer for `size_bytes`. After the table's checks, `object_endpoint`
resolves each host the turn asks, as a turn does, and reads the credential file.
`object_rows` reads the 20 newest current rows (`--rows`, 1 to 10,000), passing over
each row a turn would not copy because it is marked deleted or private, or the rows each
`--row <id>` names. It checks each row's object columns and buckets as a turn does, and
reads its object whole through the same signed reads, checked against the row's size and
SHA-256. It reads at most 1 GiB of objects (`--max-bytes`), and skips each row whose
object would take it past that bound. A row it passes is one a turn can read.

```bash
loom-source-sync table-check --profile /etc/loom-source-sync/profiles/recordings.json --rows 50
```

The check prints one line, which the closing count counts once, with an indented line
under it for each row that failed, naming the row's id and why:

```text
PASS object_endpoint: objects.example.com resolves to an allowed address, and the credential file reads
FAIL object_rows: 2 of 50 rows failed
    rec-1288: sha256 differs
    rec-1201: missing
table-check: 10 passed, 1 failed
```

The reasons are `size differs`, `sha256 differs`, `served encoded`, `missing` (404),
`refused by the bucket` (any other refusal of the object), `outside the buckets`,
`invalid <column>`, `no current row` for a `--row` the table holds no current row of,
and a turn's error code, such as `upstream_unavailable` or `reconnect_required`, for a
read that failed as a turn's would. The checks have two minutes, plus two seconds for
each sampled row's request and the time `--max-bytes` takes at 4 MiB a second, the
slowest read a turn plans for. The rows checked by then are reported, and the rest, a
read still going among them, count as `<n> rows not fetched: out of time`, which fails
the check: the store or the table answered slower than a turn plans for, and a turn
would cut those reads too. A check whose byte bound alone left every row unread prints
`INFO object_rows: <n> rows not fetched: past --max-bytes <bound>`, and counts neither
way.

## Documents an owner's service pushes

A `push` source is one whose documents the owner's own service sends: no worker process
runs for it. The service account the service runs as is the source's worker subject, and
the SDKs' `PushSession` runs one turn of the worker protocol from the service: a claim,
`stored` to skip what is already stored, `put_batch` to send the rest, and commits.

### Register a push source

Every push source is assigned with the one push profile digest, the SHA-256 of the text
"loom push contract 1" (`PUSH_PROFILE_DIGEST` in both SDKs), selection `listed` and the
one item `*`:

```bash
loom knowledge source assign --namespace handbook --name pages \
  --worker-subject sa:handbook-push --reader push --ref push --generation 1 \
  --profile-digest 496002fa3640d826b415861a8df681f4efbd74b85c29cbcf9c63dcceae4e8ed6 \
  --selection listed --item '*'
```

Another digest, selection or item is refused `BAD_CONFIG` naming the field. A push
source is assigned only once every live replica runs the build that serves the push
contract: until then the assignment answers `OVERLOADED` with
`reason: "rollout_incomplete"`, since an older build would read an incremental session's
turn as the source's whole set. The service account needs the writer role on the
namespace: a claim offers a turn only in a namespace its token writes. Add
`--access mirrored` when each document carries the list of people who may read it (its
`access`): a document without one is then not stored and is counted `access_missing`. A
deployment with `LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED` off refuses that assignment
with 422 `BAD_CONFIG`, `reason: mirrored_sources_off`. Search trusts a stored list for
the source's `permission_lag_bound_s` after its `checked_at`, so a session sends a
document again, with its current list, once the list its copy holds is older than half
that bound, even at the same revision.

### Run a session

```python
from loom import Agent, PushSession

agent = Agent("acme", "handbook", "handbook-push")
async with PushSession(agent, namespace="handbook", source="pages", full=True) as push:
    for page in pages:
        await push.put(
            {"id": page.id, "title": page.title, "text": page.text, "revision": page.etag}
        )
    result = await push.finish()
print(result.status, result.written, result.unchanged, result.retired, result.refused)
```

```typescript
import { PushSession } from "@clickhouse/loom";

const result = await PushSession.run(
  agent,
  { namespace: "handbook", source: "pages", full: true },
  async (push) => {
    for (const page of pages) {
      await push.put({ id: page.id, title: page.title, text: page.text, revision: page.etag });
    }
    return push.finish();
  },
);
```

A session first asks for its turn (`knowledge.source.sync_now`), then claims it by the
source's name, so the service never takes the turn of another source assigned to the
same account. A claim answered `none` with no `attention` means that another turn of
the source still runs or that the source is not due yet: the session claims again after
the answer's `retry_after_s`, four claims and `max_wait_s` of waiting at most (60 seconds
by default), and past them raises `PushNotDue` with that `retry_after_s`. An `attention`
status such as `needs_reconnect` or `blocked` means a person must act: the session raises
`PushNotDue` at once, with no wait, and `knowledge.source.inspect` names what to do.
A document's `revision` changes whenever anything the document holds changes: one stored
and searchable at its revision is not sent again and counts `unchanged`. A text over
64 KiB is sent as gzip, and a batch carries at most 500 documents.

A document the server refuses alone is counted in `result.refused` by its reason
(`access_missing`, `too_large`, `over_cap`, `derivation_required`, …) and the session
goes on. `put()` raises `ValueError` for a document without an id, title, text or
revision, with an unknown media type or with more than 32 tags; one with a valid id is
still named and counts `validation_failed`, so a full session keeps its stored copy. A
field `put()` does not check, such as an author past its length, makes the server refuse
the whole batch: the session sends the batch again in halves until that document goes
alone, counts it `validation_failed`, or `too_large` for a request over the size cap, and
goes on. A dependency the server reports down ends the turn: the session raises
`PushError` with the server's code, `retry_after_s` and the class the server gave the
failure (`category` and `retryable`), and never waits inside a turn. Run the session
again after the wait; the documents it already sent are found stored. An embedding call
Loom does not send for its endpoint ends the turn the same way, with code
`MODEL_ENDPOINT_INSECURE`, the category `configuration` and no wait: the session fails
again until the endpoint is fixed
([model endpoint posture](../architecture/security.md#model-endpoint-posture)). An
exception in the service's own code ends the turn as failed, and leaving the session
without `finish()` ends it partial, or failed when sending what is left fails. A server
that does not serve the push contract (`push_contract` in a claim's `server_features`),
as during a rolling upgrade, gets its claimed turn ended and the session raises
`NotAppliedError`.

### Complete and incremental sessions

- **Full** (`full=True`): the session names the source's whole set. `finish()` retires
  every copy the session did not name, 40 a commit, under the share guard: a session that
  would retire more than a tenth of a source of 20 copies or more retires none, and
  answers `status: "held"` with `absent_held`, until a person accepts the loss
  ([a held retirement](#a-held-retirement)).
- **Incremental** (the default): the session adds and changes documents and retires none.
- `finish(complete=False)` ends either kind partial: nothing is retired.
- A full session that names no document retires nothing: `finish()` ends its turn partial
  and raises `PushError` with the code `EMPTY_LISTING`, as an empty set is more likely an
  export that failed than a source to empty. Remove the source to retire every copy.

A push source's turn is full only when its owner asks for a full one: the age of its last
full listing, which makes other sources' turns full, never does, so an incremental load
is never read as the whole set. A full request waits until a full session serves it, so
an incremental session that claims the turn it made full, such as after a full session's
process stopped before its commit, ends that turn partial and leaves the request waiting.
A full session's `sync_now` makes a plain request that waits a full one. When a running
turn holds the plain request, the full one waits beside it, and should that turn end
partial, a full session can still claim a turn that is not full: it ends that turn
complete, which answers the plain request and retires nothing, and raises `PushError`.
Run it again.

No worker runs a push source on a timer, so its copies are served only while its owner's
sessions keep ending without an error. Once the source's last turn without an error
(`sync.verified_at`) is older than `LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`
(36 hours by default), its copies are withheld from search until a turn ends without
one; past `LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_MAX_AGE_SECONDS` (7 days) they are retired
([configuration](../reference/configuration.md)). An owner that pushes less often keeps
them served with an empty incremental session:

```python
async with PushSession(agent, namespace="handbook", source="pages") as push:
    await push.finish()
```

### A set larger than one turn

A turn lasts `turn_ends_in_s`, the server's `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`
(600 by default), and a full session must end within it. With less than 30 seconds left
the session raises `PushTurnExpired`, naming the documents it sent. Load a larger set
with incremental sessions, then run one full session that names the stored, unchanged
documents with `keep()` instead of sending them:

```python
def document(page):
    return {"id": page.id, "title": page.title, "text": page.text, "revision": page.etag}


for start in range(0, len(pages), 20_000):  # the first load, a turn each
    async with PushSession(agent, namespace="handbook", source="pages") as push:
        for page in pages[start : start + 20_000]:
            await push.put(document(page))
        await push.finish()

async with PushSession(agent, namespace="handbook", source="pages", full=True) as push:
    due = set(await push.keep(page.id for page in pages if not page.changed))
    for page in pages:
        if page.changed or page.id in due:
            await push.put(document(page))
    await push.finish()
```

The full session sends ids alone for the kept documents, so it fits one turn, and it
retires the copies whose documents the set no longer holds. The source's `max_documents`
bounds its copies as any source's: a new document past it is counted `over_cap`.

On a mirrored source, a kept document whose stored list is older than half the source's
`permission_lag_bound_s` needs its list sent again: `keep()` returns those ids, which
the session still names, and `put()` sends each with its current `access`. A kept
document left unsent keeps its copy, which search stops serving once its list is older
than the bound. On any other source `keep()` returns no id.

### Owner webhook and derived documents

A table or push source can name an owner webhook and say its documents are derived. Both
are kept on the source's card and set by the assignment, which only the subject that
assigned the source sends again; an assignment that leaves one out keeps the card's.
`knowledge.source.update` does not set them, since any namespace admin edits a card's
description and tags:

```bash
loom call webhook.register --org acme --namespace handbook url=https://owner.example.com/loom \
  secret_ref=LOOM_WEBHOOK_SECRET_ACME__OWNER 'events:=["source.erasure_notice"]'
loom knowledge source assign … --owner-webhook <its webhook_id> --derived true
```

- `--owner-webhook` names a webhook of the namespace that takes `source.erasure_notice`;
  any other id is refused `VALIDATION_FAILED` with `reason: "owner_webhook_unknown"`, and
  `''` clears it. A namespace admin reads it as `card.owner_webhook` in
  `knowledge.source.list` and `inspect`. A webhook registered without `events` takes only
  the memory events: the notice goes to a webhook that names it. Its body:

  ```json
  {
    "type": "source.erasure_notice",
    "event_id": "5f0c…",
    "org": "acme",
    "namespace": "handbook",
    "source": "pages",
    "source_id": "0b7e…",
    "documents": 12,
    "erasure_id": "er-1",
    "raw_copy": "owner_managed",
    "occurred_at": "2026-09-20T12:00:00.000Z"
  }
  ```

  `raw_copy: "owner_managed"` says Loom erased its copies and not the owner's
  ([owner-managed copies](../architecture/source-governance.md#owner-managed-copies)).
  A namespace or person erasure that reaches the source's copies sends it once Loom's
  own deletes are done; a source with no owner webhook gets an email at the verified
  address of the account that assigned it, when the server sends mail. The erasure's
  `erasure.status` lists each notice under `owner_notices` with its channel and state.

- `--derived true` says the documents are produced from Loom reads. Each document then
  declares the namespaces it was produced from (`labels`, `[]` for content from outside
  Loom) or a run whose reads it derives from (`derived_from_run`); one that declares
  neither is refused `derivation_required`. A table maps the `labels` and
  `derived_from_run` columns ([the table](#the-table)); a push document sends them as
  its own fields. `card.derived` shows the flag to every reader of the source.

Both wait for every live replica: until each runs the build that stores them, the
assignment answers `OVERLOADED` with `reason: "rollout_incomplete"`, and so does
`webhook.register` with `source.erasure_notice`.

## Related

- [Document sources: a source a worker syncs for an agent](../architecture/document-sources.md#a-source-a-worker-syncs-for-an-agent)
- [Document source worker boundary: the sync worker](../architecture/mcp-source-worker-boundary.md#the-sync-worker)
- [A document worker beside an account host](document-worker-beside-a-host.md)
