# Sharing knowledge

A collection is a namespace that only grants open. A grant can name a person signed in
to Loom, or an end user, group or agent of a service in front of Loom. A collection
inherits the grants of the collection it sits in. This page describes that model, why it
has this shape, and what it costs.

## The model

```mermaid
flowchart LR
    G["end-user token<br/>(signed per request)"] -->|"sub: user:u1<br/>agent: agent:a1"| R["request runs as user:u1"]
    R --> P["principals:<br/>user:u1, its groups, agent:a1, everyone"]
    P --> M["each principal's grants<br/>(cached grant maps)"]
    T["collection tree<br/>(loom.collections)"] --> D{"best role on the collection<br/>or an ancestor"}
    M --> D
    D -->|">= required"| A["admitted"]
    D -->|"otherwise"| X["refused"]
```

- **Collections.** A collection is a namespace with `kind = 'collection'` and a row in
  `loom.collections` naming its parent. `collection.create` makes one (the creator holds
  `admin`), `collection.move` puts it under another collection or detaches it,
  `collection.list` lists the ones the caller can read, each with the caller's role there
  and its title and description (the dashboard's Documents page shows them). With
  `include_document_counts=true`, each returned collection also carries its direct live
  document count, excluding child collections. Counts read the same current document
  metadata as `knowledge.list`, which can lag a commit awaiting publication. Without
  that option, `document_count` is null. Only namespaces authorized for the returned
  page are counted, in one grouped query. When a read that decides which collections
  the caller reads (a grant, a group's members) fails without an outage,
  `collection.list` answers 503 `BACKEND_UNAVAILABLE`, retryable, rather than list only
  the caller's own collection as if it were all of them.
  `collection.delete` takes one out of the directory and the tree (its children become
  top-level) once an erasure of it has taken what it holds off disk
  (`namespace.delete` refuses a collection). A
  deleted collection's name is never used again, and no grant reaches it any more. A
  document lives in one collection and follows its grants from the moment it is written;
  `knowledge.move` writes it into another, whose grants it follows from then on, and
  deletes it where it was ([moving documents](../features/knowledge.md#moving-documents)).
- **Collections in the namespace lists.** `namespace.list_mine` gives a collection
  `kind = 'collection'` from its directory row; a `col-` name with no row takes
  `collection`, or `personal` for `col-me-…`, from its reserved prefix, so it still reads
  as a collection. Each `list_mine` row also carries the directory's `title`.
  `namespace.list` leaves out the collections the caller cannot read. When the read
  that decides them fails without an outage, it lists the other namespaces, `degraded`
  names `identity: collections_unread`, and the answer counts as the server's failure.
  `namespace.list_accessible` answers 503 `BACKEND_UNAVAILABLE`, retryable, when a read
  its list needs fails that way. A refusal
  on a collection says "cannot access the collection 'org/name'", chosen by the prefix
  alone, so it reads the same whether or not the collection exists. The dashboard never
  shows a collection as a namespace: the Documents page lists them, the token form and Flow give
  them a Collections heading of their own, and admin Users tags each grant on one inline
  ("collection Research · writer"), each by its title, and another person's own collection
  as "personal collection".
- **A collection's name and its title.** The name is the address: grants, search scope,
  audit and erasure key on it, so it is unique in the org and never reused. The title is
  what people see; titles repeat. `collection.create` with `derive_name` takes a title
  and derives the name (`server/identity/domain/collection_names.py`): the title's slug
  (`col-q3-plans`), else the slug with a four-character suffix hashed from the request,
  so a retry walks the same names. For a derived create, within one parent a title names
  one collection (at the top level, one per creator): a create whose title one already
  has answers it with `created: false`, which makes it safe to retry and a folder upload
  safe to repeat. A create that names the collection keeps the title it is given, without
  that check. A title is what people read, not an identity: two titles can look alike
  (letters from different scripts do), and the address tells the collections apart; the
  dashboard shows it beside a title that looks like another. The title sits in
  `loom.namespaces.title`, beside the description: every writer of an existing directory
  row copies the row whole, so a build that does not know the column keeps it. A name
  already used answers `COLLECTION_NAME_TAKEN`, saying whether a deleted collection held
  it, with a free name to use instead.
- **Only grants open a collection**, and only one in the tree: a `col-` name that was
  deleted, or never created, admits no one but a platform admin. A collection is known by
  its name (`col-…`; the prefix is reserved: `namespace.register` and `namespace.restore`
  refuse it), so `check_authorized` hands it to `server/auth/sharing.py` before any other
  rule, with no read, but for the ops that administer access: an org admin's own token
  passes those on a shared collection the tree holds, never on a personal one or a name in
  no tree ([what an org admin reaches](security.md#what-an-org-admin-reaches)). A token's
  namespace claim, an org admin role and the code-namespace rules open no collection to a
  read or a write; a scoped or delegated token reaches one no further than its own claim
  names it, and a delegated one no further than its creator's role there, read from the
  creator's own grants, groups, `everyone` and `public` as the creator's own requests read
  them ([security](security.md#tokens)). A token with an `ns_write` claim
  writes no collection outside it (it holds `viewer` there at most), as on any namespace.
  A platform admin passes, for operator erasure and export.
- **Principals.** A request holds its subject, every group whose members include it, the
  agent its end-user token signs in, `everyone` and `public`. A grant names any of them: a
  login handle or email, an `sa:` service account, `user:<id>`, `group:<id>`,
  `agent:<id>`, `everyone` or `public`. Groups, agents, `everyone` and `public` hold
  grants on collections only.
- **Inheritance.** A collection's role for a request is the best role any of its
  principals holds on the collection or on one of its ancestors, at most eight up. A child
  only adds to what its parents give. To make a child narrower, detach it: it then keeps
  its own grants only.
- **Imported copies.** A grant on a collection, or on one it sits in, opens every copy
  its `collection_wide` sources imported, whatever the provider permits
  ([who reads a source's copies](../features/knowledge.md#who-reads-a-sources-copies)). A
  connected source stops, and its copies are retired, when its owner no longer holds
  `writer` on the collection in their own name
  ([connected accounts](document-sources.md#connected-accounts)).
- **Personal collections.** Each end user has one, `col-me-<hash of org and user>`; a
  request names it `namespace: "@me"`, which only the server maps. Its name says whose it
  is: it admits that user (as admin) and no one else (an org admin's export of that user
  reads it, see below), takes no grant, sits in no tree, and needs no setup (its
  directory row appears with its first write). It holds the user's own documents (their
  files, a chat's attachments), chunked and embedded whatever their text holds, and the
  memories a chat writes for them. A message the user saves from a chat is not a
  document there; see [Saved messages](#saved-messages).

## Saved messages

A chat's saved message is a conversation turn flagged for its user:
`conversation.save_message` saves one, `conversation.unsave_message` withdraws it,
`conversation.list_saved_messages`, `conversation.saved_status` and
`conversation.search_saved_messages` read them
([Saving single messages](../features/conversations-and-sessions.md#saving-single-messages)).
The same five ops serve both ways a chat runs in front of Loom:

- **A chat that records its conversations** in its own namespace writes the transcript
  with a namespace-scoped writer token and calls these ops with a token pinned to the
  user (`read_user_id`). Saving a turn the transcript holds flags it in place, so the
  message is stored and embedded once; the transcript row decides its owner, so two
  users never both save one turn, and compaction keeps a saved turn.
- **A chat that signs end-user tokens** calls them with `namespace: "@me"`. The other
  conversation ops refuse an end-user token (it is pinned to one user, and a thread has
  no user axis to bound), so no transcript lives in a personal collection: a save there
  stores the text the request sends as a saved-only row, and unsaving it removes the row.
  As under the pinned token above, a body naming another user is refused with 403.

A save that is not indexed answers `indexed: false` with a `reason` (listed on the
feature page). A client draws a conversation's saved state with one
`conversation.saved_status` call, and a user erasure takes the user's conversation rows,
saved ones included.

## Collection spend policy

[`collection.budget_set`](../reference/operations/collection.md#collectionbudget_set)
lets a collection's admin change its USD cap over the current hour and the 24 before
it, its separate named-user cap and its budget warning inbox. An omitted field keeps its
stored value; a zero cap inherits the server default, and an empty inbox disables
warnings. A warning inbox must belong to the same collection. Personal, missing and
retired collections cannot be configured through this operation.

The audited operation holds the directory-row claim from read through write and carries
every unrelated directory column forward. It changes no collection membership, tree,
visibility or login state. `namespace.register` refuses collection names. Budget status
and admission guards read the same directory columns for collections as for other
namespaces; the operation changes no spend events or enforcement thresholds. Both
adjacent builds read the same stored fields, so the operation requires no schema change.
The Documents page's collection menu provides the same budget controls.

## Identity

A service in front of Loom (a chat app) signs a short-lived token for each request it
makes for one of its users, with a key registered for it as an end-user issuer
(`LOOM_JWT_END_USER_ISSUERS_JSON`: issuer → the orgs it may sign for, and its RS256 keys,
fetched from its `jwks_url` or listed by kid). The token names the user (`sub:
user:<id>`), one of those orgs, its own id (`jti`), and, when the request runs inside one
of its agents, that agent (`agent: agent:<id>`). `server.auth.jwt` verifies it into the
request's identity: subject `user:<id>`, the `viewer` role of an org member with no claim,
and reads pinned to that user's rows (`read_scope = own_user`). There is no long-lived
secret per customer, and no header can name a different user.

| An end-user token may name              | It may not                                                   |
| --------------------------------------- | ------------------------------------------------------------ |
| one user and one agent, in a listed org | name an org its issuer does not list, or none                |
|                                         | carry namespaces, roles, a read scope or an audience         |
|                                         | lack a `jti`                                                 |
|                                         | live longer than `LOOM_JWT_END_USER_MAX_TTL_SECONDS` (5 min) |
|                                         | be signed by a key of another issuer                         |

An end-user key verifies only its own issuer's tokens, and only as an end user: it can
never sign a Loom-shaped token (another `sub`, roles, Loom's own issuer). The agent is a
signed claim because an agent's grants widen what the request reaches; the service
decides who may use which agent before it signs one in, so Loom keeps no copy of that.

An issuer's `orgs` are exact names or `prefix*` patterns, never `*`: one issuer serves the
orgs of its own deployment, and a stolen key reaches no other. A process fetches a
`jwks_url` at the first token it sees from the issuer, and again at a use past
`LOOM_JWT_END_USER_JWKS_REFRESH_SECONDS` (5 min) while the old keys serve; a token whose
`kid` the keys lack fetches again at most every 30 s, so a key the issuer rotates in
verifies within that. When a fetch fails the last keys serve until
`LOOM_IDENTITY_PROVIDER_KEYS_STALE_S` after the last fetch that worked; with none, the
issuer's tokens are answered 503, never admitted (`server/auth/issuer_keys.py`). A key is
never both an end user's and a federated one (`LOOM_JWT_PUBLIC_KEYS_JSON`), compared by key,
not kid: a federated key verifies Loom-shaped tokens.

Ids are lowercase (`server/core/principals.py`), so two spellings never name one user; a
SCIM member is the service's own lowercase user id, not an identity provider's. Of the
org-level ops (those that name no namespace to gate), an end user may call only
`collection.create`, `collection.list`, `namespace.list_mine`, `grants.pending_for_me` and
`mentor.guide` (the static agent guide).
An end-user token is served by the op endpoint and `knowledge.download`; MCP, `/v1/me/*`,
the admin routes and the task watch refuse it (403). A trusted caller
(`LOOM_TRUSTED_CALLERS`) acts for Loom subjects only and cannot assert a subject spelled
like a grant principal (`user:`, `group:`, `agent:`, `everyone`, in any case, bare or
after a `/`), nor `-`, which stands for no caller. One user is cut off by revoking their
tokens (`loom revoke-token --subject
<org>/user:<id>`, the org named: `user:<id>` names one person per org, so a bare id
revokes no end user's token) and grants, or by erasing them. `/oauth/revoke` revokes
nothing for an end-user token: its `jti` is its issuer's to choose, and the revocation
list spans the deployment, so revoking it there could name another org's token or subject.

**Everyone** is a built-in principal every request acting in the org holds: a grant to
`everyone` on a collection opens it to the whole org (a chat app's "public"), with no
group to keep in step with the org's users. No token is ever `everyone`.

**Public** is the principal every caller holds, as every caller holds `everyone`, for
what may reach anyone a reply goes to. Its grant opens the shared collection it names
and none of that collection's children, and at most to read: a `public` grant above
`viewer` counts as `viewer`. It opens no personal collection. No grant is written under
`public` but such a public grant, no token is ever `public`, and no account takes it as
its login handle. A person's grant ranks a row under `public` as no grant of theirs,
and revoking a person never takes the public principal's rows.

The public's grant stops at its collection because a person decided it on that
collection's dry run, which counts that collection alone. A child created or moved under
it later was never counted, and would otherwise reach anyone a reply goes to with no org
admin's confirm. Everyone in the org is a bounded set of people, so `everyone` keeps
walking the tree; the public is not, so each collection it reads is granted on its own.

**An agent's files** go in a collection of its own (say `col-agent-<id>`) granted to
`agent:<id>`: whoever the service signs in with that agent reads them. An agent's search
and listing name its collections explicitly (`knowledge.search` and `knowledge.list` with
`namespaces`), each checked as a read of its own, so it never reaches another agent's
files; a chat's attachments go in the user's `@me` with the conversation as their
`session_id`.

**Groups** come from one place: SCIM `/scim/v2/Groups`, written with a token of the org's
admin. The group lands in that org; a member is a user id, held as `user:<id>`.
Membership is read by Loom on every request, never claimed by a token, so removing a
member takes effect within the consistency window below.

### Public grants

`grants.create` of `public` is its own path (`server/identity/app/public_grant.py`). It is
refused unless the collection is shared and not restricted, the role is `viewer`, the
grant lists no field class (one would unmask its fields to anyone), and the caller is an
admin of the collection and an org admin (`authz.org_wide_admin`). The op's gate admits an
org admin on every shared collection, so the handler asks the gate again for the admin
role without the access administration flag, before it reads the classification: an org
admin with no admin grant there is answered as for a missing collection. Then, until every
live replica runs the audience migration, it
refuses with 503 `OVERLOADED`, `reason: "rollout_incomplete"`, and a 30-second retry
(`machines.require_fleet`), so no older build serves a child of the collection under
`public`. A dry run counts what the grant opens and what stays withheld, over what the
caller reads, and writes what every reader may be told of it in an audit row of its own
(`grants.public_preview`), waited for. The confirm sends back the dry run's hash, which
covers the collection's live grants, its label settings and the removal entries the grant
would lapse (`namespace_labels.lapse_entries`), never a count: the hash computed again
must match (else 409 `preview_changed`), and the caller's own record with that hash must
exist from the last day (else 409 `preview_required`). A dry run hashes before it counts,
so a change that lands while it counts makes the confirm's hash differ and the person
never confirms counts the hash does not stand for; one read of the entries the grant
lapses gives the hash its entries and the counts their places. A confirm first finds its
caller's record, which never changes once written, and counts, since a count of a large
collection could outlast the claim's bound; then under the collection's account claim it
reads the directory row's classification as stored, past the process's snapshot (else 422
`public_grant_restricted`), computes the hash again and writes: a change of the directory
row holds the same claim, so a restriction that lands first refuses the grant, and two
confirms never pass the same check. The hash computed again reads the label state, the
grants and the collection tree the lapse rule rests on from the store, past the process's
caches (`grant_cache.stored_reads`), so a change another replica committed first refuses
the confirm before this one polls the watermark. The confirm writes the row as any grant
(`store_grant` with `public_grant`), whose governance journal record widens. Over MCP the
subject `public` is a field only a person gives (`Operation.person_fields`), so an agent's
call is refused with `OP_NOT_ON_MCP`.

The counts are taken over what the dry run's caller reads, and every reader of the
collection reads its audit rows, which every build answers as stored. So the dry run's
record and the confirm's row keep only what the grant opens that no read scope or removal
entry narrows (`PublicGrantOpened`): the collection's own documents that carry no removal
entry, which every reader of it reads (`own_document_counts` counts them in the same scan
as the caller's), and its feeding sources. The documents the caller reads are counted
under its removal entries and its memory rows inside its read scope, and what stays
withheld names the places of the caller's reach and counts the label sets its scope
admits, so these are answered to the caller and never stored, and the confirm answers them
as counted again (`applied`), over the removal entries its hash pins. The hash covers
those entries, so both rows hold it keyed with the root secret (`preview_hmac`), and the
confirm keys the hash it is sent the same way to find its record: a reader without the key
cannot test a guessed place against the stored value.

`collection.move` is journalled by its effect on who reads the collection: each side's
reach is that of the collection's lineage under the parent (`sharing.reach_map`), the
collection first, where a public grant counts on the collection alone. A move under a
collection granted to the public so records no widening for the public, which reads the
moved collection no more than before.

## Reading for an audience

A content read (an op that answers content, and `knowledge.download`) may name who will
read its answer. Loom then serves only what both the caller and that audience may read,
so a reply posted to a channel draws on nothing a member of the channel could not open
(`server/auth/reach.py`).

| Audience                        | Reads                                                                                                                                                                                                                      |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `user:<handle>`, `user:<email>` | That person's reach: their direct grants, the collections they, their groups, `everyone` and `public` read, the org-readable repositories, and the repositories whose audience grants name one of their groups or `public` |
| `group:<id>`                    | The collections the group, `everyone` and `public` read, the org-readable repositories, and the repositories whose audience grants name the group or `public`                                                              |
| `everyone`                      | The collections `everyone` and `public` read, the org-readable repositories, and the repositories whose audience grants name `public`                                                                                      |
| `public`                        | The collections `public` reads, and the repositories whose audience grants name `public`                                                                                                                                   |

An org-readable repository counts for an audience only while neither its entry nor its
directory row restricts it, as the gate decides. A restricted one reaches a person
audience through that person's direct grant on it, or through its audience grants naming
one of their groups, and a group audience through its audience grants naming that
group; it never reaches `public`. A repository branch that takes its trunk's readers is
read by every audience that reads the trunk. A narrowed read whose directory, or whose
repositories' audience grants, cannot be read answers 503 `audience_directory_unread`, a
retryable refusal, and serves nothing.

A request names the audience in the op's `audience` field or, over HTTP, the
`X-Loom-Audience` header; a token can be bound to one by its `aud_principal` claim, and
then every content read of the token is answered for it. The value is lower-cased; a
person is matched by a verified address or handle. An audience only narrows: what the
audience reads and the caller does not stays refused. An audience that is the reading
person narrows nothing: a person's own token, a delegation's, or a trusted caller acting
for the person with `acting_for: strict`, which reads only what that person may read. A
trusted caller acting for a person by attribution reads under its own token's roles, not
as that person, so every audience narrows it, the person's own included. A person is
counted with at most `LOOM_KNOWLEDGE_IDENTITY_MAX_GROUPS_PER_READER` groups; past it no
group of theirs counts.

Under any other audience a read also leaves out:

- personal collections, and the rows of any one user: it reads the rows of no user
  (`user_id` `-`), as every reader of the namespace does. A document's end user records
  who wrote it, so a document is read as its namespace is;
- documents mirrored under one person's access, and live reads of a connected account: a
  search's live leg is `skipped` with reason `audience`, or `partial` with it when the
  live sources' search operations of the namespaces read were searched, and a
  `live.query` call to a source that reads a person's account answers `skipped` with
  reason `audience`;
- the legal hold fields of documents and sources, the holds a source's revocation purge
  names, and the holds the refusal of a write would name (`LEGAL_HOLD`), which a
  namespace's administrators read ([who sees a hold](legal-holds.md#who-sees-a-hold));
- what the source list, a source's inspect and the catalogue answer to a namespace's
  administrators or to a platform admin alone, and the email addresses of a meeting's or
  a chat's participants: each read answers as to a reader who is no administrator
  ([access follows the source](document-sources.md#access-follows-the-source),
  [reads](discussion-contract.md#reads)).

The gate decides the audience after the caller, in every form it takes
(`authz.check_authorized`, `row_reach`, `row_in_scope`, the cached gate). A namespace the
caller reads and the audience does not is refused in the words of a namespace that does
not exist, and a read over many namespaces drops it. `live.query` names a namespace in
each call's address rather than in a field and checks each against the caller and the
audience (`LiveReach.admits`): a call to an operation in a namespace the audience does
not read answers `not_found`, as an operation that does not exist does, and runs nothing.
So does an operation its spec keeps to a role or a subject (`LiveReach.audience_admits`):
the audience reads as a viewer and is no subject, whatever the caller holds. A live
source's rows carry no user, so a token pinned to one user is refused `live.query`, while
a read for an audience, which serves the rows of no one user, is served
(`read_scope.AUDIENCE_SCOPED_OPS`). What the audience reads is read once per request from
the cached grant maps, never per namespace. Each search leg an audience
cut that does not count what it cut answers `partial` with reason `audience`, so the
answer never reads as complete. The documents leg, and the memory leg of an `all_mine`
search, count instead: their ranked reads also rank the namespaces the audience cut,
which the gate noted after the caller's own check passed, serve none of their rows, and
count in `withheld.audience` those their ranking windows held ahead of the last row
served. Such a leg stays `searched` unless the audience also cost it what no count covers
(the mirrored copies of the namespaces it reads, the memories of one user). An answer
that lost no candidate reads complete for the audience, and the summary never states the
count ([withheld and trimmed](../reference/read-envelope.md#withheld-and-trimmed)). The
answer echoes the audience sent (`audience`, left out when none was). An authority
Loom keeps for an owner, such as a source's registration, is decided for that owner
alone, never for the audience of the request that reads it. A route that verifies a
bearer, other than the op endpoint, the download, the chat route and MCP, refuses both a
token bound to an audience and an `X-Loom-Audience` header with `audience_unsupported`,
with a token or without, once the token is verified; `/v1/whoami` reports the audience
instead, and `/v1/health` serves its anonymous view. Over MCP, a tool call names its
audience in its `audience` argument, and a request that sends the header, a session's
`DELETE` included, is refused: one connection serves many turns. The namespace MCP fills
into a `loom_search` that names none is the caller's own, which a group, `everyone` or
`public` audience never reads, so under such an audience the search is addressed, among
the namespaces of its knowledge fan-out that both read, to the one named after the
caller, else the first of them the caller reads by its own claims and grants rather than
a platform or org admin's reach (`caller_home.first_home`), and is refused as having
nothing to search when there is none. A `loom_fetch` of `items` that names no namespace,
each item naming its own, is addressed to the first item's namespace both the caller and
the audience read, asked in the gate's order, else the first item's, which the gate
decides as any other: its refusal is the same whether or not the audience reads a
namespace the caller does not. On the `assistant` toolset the connection sets the
namespace, and no audience moves it. A grants-only bot's content read, which the gate
refuses whatever it names, reads for no audience on either transport: its audience is
not looked up, so no `audience_unresolved` tells it whether a group has a member or a
person exists, and over MCP the audience does not address the call. The gate refuses it
on the namespace it names or the one filled in, in the words of a namespace that does
not exist (`AUTH_INSUFFICIENT`), never as having nothing to search. The person erasure's
preview and export are refused 403 `grants_only` by name instead. A token pinned
to one user's rows is served on any content read and on the download only under
`user:<the person it reads as>`, spelled as the request names that person (the token's
subject, or `X-Loom-On-Behalf-Of`); any other audience is refused `audience_user_rows`
before it is looked up, so the refusal is the same whether whom it names exists. Another
spelling of the same person, which only the directory could tell, is refused as well. A
pinned token that reads as no person (an end-user token, a service account's token
pinned with `--read-user-id`, or a caller acting for a person by attribution) is refused
under every audience. A token bound to an audience gets its `initialize` and
`server/discover` instructions without the caller's profile, and the primer's other
surfaces (the `loom` prompt, `resources/read` and the `loom_activate` tool) refuse it
with `audience_unsupported`: the primer is the caller's own. A bot registered with
`require_audience` gets each of these surfaces without its profile.

| Refusal                         | When                                                                                                                                                       |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 400 `audience_conflict`         | The field and the header name different audiences                                                                                                          |
| 403 `audience_bound`            | The request names another audience than the token's `aud_principal`                                                                                        |
| 422 `audience_unresolved`       | No audience, no group of the org with a member, no person of the org, or unreadable members                                                                |
| 403 `audience_user_rows`        | The request names an audience and a user's rows, or its token is pinned to one user and the audience is not `user:<the person it reads as>`                |
| 403 `audience_unsupported`      | The op, a route outside the op endpoint or an MCP request cannot keep its answer to the audience                                                           |
| 503 `rollout_incomplete`        | `assistant.ask` and the chat route under an audience, while a live replica does not read an audience-bound token ([answer sets](answer-sets.md#audiences)) |
| 503 `audience_directory_unread` | The namespace directory or the repositories' audience grants, which decide the repositories the audience reads, could not be read                          |

### Audiences and code

A repository is read under an audience by its maintainers' or its operator entry's
choice, not by a grant: its `audience_grants` names the groups and `public` it is served
to ([audience grants](../features/code-index/repositories.md#audience-grants)). A
repository served to `public` is served to every group, to `everyone` and to each
person too, as a collection `public` reads is, and one served to a group is served to
each of its members. The org-readable repositories are served to every audience
of the org; a branch that takes its trunk's readers is served as its trunk is; `public`
is never served from a restricted repository. Each process holds an org's grants as one
grant-cache value, dropped on a change in the org within the watermark poll, and narrows
a repository's stored grants by its own operator entry at once
(`server/code/app/repo_audience.py`). A table that cannot be read refuses the read with
503 `audience_directory_unread` rather than guess.

`code.search` over several namespaces, or a repository group, under an audience searches
only those the audience reads, after checking the whole list, with the namespace the
request names or the deployment's default, on the caller's own grants: a namespace the
caller cannot read is still refused, and one the audience does not read is never refused
for the audience, whatever its place in the list. The others are counted, not searched:
the count holds their lexical candidates, at most the lexical leg's pool of each, on the
lexemes the lexical leg of each would search for the question alone: the identifiers
`expand` proposes take a model call, which the count does not make. While
`LOOM_CODE_SEARCH_QUERY_MAX_TOKENS` is above 0, a question of more than that many
lexemes, counting those identifiers, is searched without the issue template's headings
and by its rarest lexemes in each namespace, which the leg picks from that namespace's
corpus statistics (`query_trim.select_rarest`). The count reads those statistics too,
and counts the namespaces that search the same lexemes in one statement. Each statement
of the count is best effort: it is sent only when one of the slots all such counts of a
process share and a ClickHouse pool slot are free at once, and is otherwise refused,
which leaves the namespaces uncounted. The counts' slots are an eighth of
`LOOM_CH_POOL_MAXSIZE`, at least one, or 8 when the pool is unbounded, apart from the
other kinds'
([best-effort lane](clickhouse.md#statement-classes-deadlines-and-traffic-classes)). A
count sends at most half of them at once, at least one: from 2 slots (a pool of 16 or
more) two counts fit, and below that one count takes them all and a second is refused.
Its statements end with the fan-out's deadline. A search with `legs="vector"` runs no
lexical leg, and nothing is counted for it. The answer's `coverage.withheld.audience`
carries the count.

The count is a lower bound on what the search would have read in those namespaces in
two cases. When the vector leg would fill its pool there, as the default hybrid search
does over a namespace whose chunks are all embedded, that leg reads the 200 nearest
chunks with no cut-off, and the count stops at 200. When the vector leg would read less
(`legs="lexical"`, no embedder or a failed embedding, a namespace still embedding, a
vector shortlist under 200), the count reads the lexemes the lexical leg would search,
so that leg would read every chunk the count holds. With `expand`, this second case
holds only while the leg does not trim, as the identifiers then only add to what it
reads: a question that the leg trims with them can count higher, since the trim keeps
identifiers first. Neither case covers a search answered before its legs run or with
the legs narrowed: the symbol route can answer a symbol-shaped question alone or confine
the legs to the identifier's chunks, and a `pattern` that matches more files than
`LOOM_CODE_SEARCH_PATTERN_MAX_FILES` is refused.

The code leg is `partial` with reason `audience` whether or not the count finds any, and
`withheld.audience` is left out when it finds none. A count that is not made
(`legs="vector"`), has a statement refused because the ClickHouse slots for best-effort
work are busy, fails, or does not finish inside the fan-out's deadline leaves the read
served with no `withheld.audience` and names `code_index: audience_uncounted` in
`degraded`.

Every replica narrows a read by its audience once every live process runs the build
that does; `ops.capabilities` reports `audience: enforced` from then, and `pending`
before. A build before it serves the field unread and names it in `ignored_args`, so an
answer without the echo was not narrowed. `loom.read.audience` counts by outcome each
narrowed request its op answered or its audience cut, alike over HTTP and MCP. The server's
own reads under a token's audience (the mentor's profile and brief) bind and resolve it with
`metered=False` and tick nothing. The mentor's code listing notes what it cuts on a binding
of its own, under the reach of the request in hand too; a label scope it resolves there is
that request's own, shared with the request's reads of the namespace.

### Rows derived from other namespaces

A write built from reads of namespaces its target's readers may not hold is stored in the
target's derived shadow, `<namespace>~derived`, with a label naming those namespaces. A
read that names the target serves such a row only when the request, and under an audience
the audience too, reads every namespace the label names, and answers it under the target's
name; an org-wide read never serves one. Under an audience the caller alone could read it
through, the row is withheld, never served ([labels](labels.md#storing-a-labelled-write)).

## Field classes

A facet field can carry a class, and its values then read as `masked` to a reader whose
access does not include the class (`server/core/field_classes.py`,
`server/auth/field_access.py`, `server/knowledge/app/field_masking.py`).

A source profile's facet rule names the class in `field_class`
([source profiles](../guides/source-profiles.md)). The classes are the built-in
`contact`, `customer_id` and `security_posture`, and the custom ones
`field_classes_custom` defines; a profile rule or grant naming any other anew is refused
422 `field_class_undefined`, so a class removed from the setting keeps the uses it has. A
field declared with a class on any source of a namespace is
classed in the whole namespace, and a field carries one class there: a rule that gives it
another is refused 422 `field_class_conflict`, naming the rule that holds the first. A
removed source's rules keep their classes, as its documents can stay: the refusal names
such a rule's source as removed, and the first profile a source added again under its name
applies replaces them. An entity kind's spec declares no class: an entity record is masked
by the names its namespace hides, below.

| Reader                                                                                     | Reads unmasked                                                                |
| ------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------- |
| An admin of the namespace by the gate                                                      | Every class                                                                   |
| Anyone else                                                                                | The classes its live grant on the namespace lists                             |
| A token on a collection                                                                    | The classes the grants of every principal it holds list there                 |
| A delegated token                                                                          | Its creator's classes, as the gate reads its creator's role                   |
| An op call or a download run through a bot or a trusted caller, or narrowed to an audience | Only the classes the caller and that bot, trusted caller or audience all read |

A person audience reads as that person, every class when the person is an admin of the
namespace by grants. A group, everyone or the public reads the classes the grants of its
principals list and never every class, as the gate reads such an audience as a viewer at
most. A bot reads the classes its own grants list, an agent of a bot no more than its bot.
A trusted caller is a party of each op call and download it carries for another subject,
read by the grants of its own subject as a person audience is, an agent of a bot no more
than its bot. With no grant of its own on the namespace it reads no class, except through
the grants it is also read by there: on a collection its own on a collection above, and
its groups' and everyone's there or above; elsewhere an inheriting service account's
creator's. An admin of the namespace is a party like any other, so an admin's read run
through a bot or narrowed to an audience shows only the classes that bot or audience reads
too.

A grant lists its classes in `grants.create`'s `field_classes`; a write that leaves the
field out keeps the classes of the subject's live grant, `[]` clears them, and a
revocation lists none. `grants.list` answers each person's classes and every class the
deployment defines. A token's claims never add a class: the grant rows are the one
authority, so a service that signs end-user tokens cannot widen what a reader sees.

What a hidden class masks, before the answer is built, so nothing recorded from it holds a
hidden value:

- the field's cells: its `facets` values and `facet_explain` entries, and a `metadata` or
  `properties` key of its name. A cell that holds a list reads `["masked"]` and any other
  `masked`, so an answer keeps its shape;
- every content field of the answer (`server.operations.content`: title, description,
  content, tags, sections, spans, marks, drafts, passages, discussion names, link
  attributes) and the few id fields that spell the item's text (a speaker, a
  participant's address, a glossary term): every whole-word spelling of a value the item
  holds under the field at any revision, in any case. A text cut out of a longer one (a
  hit's chunk and span, a passage, an excerpt, a list's preview, a synthesis's chunk, a
  grep line cut around its match) also masks the part of a value it begins or ends with
  on each cut side, at least three characters, as the cut can split a value in two; a
  whole value such as a title or a tag masks only whole spellings. A person
  value also matches its handle, an address its key. When the item's values are more
  than one read takes, its texts read `masked` whole;
- a model nested in the answer that names another item (a link's node, a replacing or
  replaced document, a mark's source) by that item's own values, under the namespace that
  stores it, and one that names the answer's own address by the values of the item the
  answer serves, a mirrored copy's for a copy;
- a derived link's `projected` values by the item they were read from, the link's end,
  under the namespace that stores it, wherever the path started: a field hidden there
  reads `["masked"]`. A derived link whose end's masking is not known serves no
  `projected`;
- a draft by the values its own address holds, as a fetch of that address serves it, in
  a fetch, a list's `drafts` and a draft decision's answer; a fetch that answers a
  mirrored copy serves no draft;
- in a live leg's rows, every cell under a column or JSON key of the field's name, a list
  as `["masked"]` there too, and each other string by the row's own hidden values;
- in the entity record `knowledge.get` of an `entity:` address serves, as in a live row,
  under the names the record's namespace hides: an identity attribute whose name, or the
  column of the catalogue's live operation it is read from, is the field's reads
  `masked`, the names read `["masked"]` when one of the catalogue's name columns is, the
  joined records read `["masked"]` when its key column is, since each joined address holds
  that record's key, and every other name and attribute masks the spellings of those
  values. A record of a catalogue its live source's approved spec no longer declares reads
  `masked` in every name, attribute and joined record wherever its namespace hides a name,
  since which column filled each is not known; one whose catalogue cannot be read is not
  served (503 `field_classes_unavailable`). Its own address, key and live call name the
  address the caller sent.

Offsets and hashes follow the masked text. A span, a turn and a hidden passage point into
it; a hit whose item may be masked answers no `text_range`, as where its chunk sits in the
masked document depends on the text before it, and a facet span that indexes no text the
answer masks is dropped. A fetch whose title or text changed answers no `content_sha256`,
and every draft of an item that holds a value under a hidden field an empty one, whether
or not it is served with its text, since a hash would confirm a guessed value: such an
answer cannot be sent as `expected_sha256` or `approved_sha256`.

Facet aggregates count a hidden field's values under the one value `masked`
(`server/knowledge/app/facet_reads.py`). A search's `facet_counts` counts each item that
holds a value of the field once under `masked`, with `distinct_values` 1, and a field
hidden in one namespace of the search and not in another counts as each namespace stores
it, a mirrored copy as its namespace's. A `knowledge.query` facets dataset reads one
namespace and the mirrors of its own sources, so a field is hidden from the whole plan or
not at all: a group by it answers the one group `masked`, its `count` the items holding a
value, and every other aggregate of it null. A facet filter that compares a hidden field's
values, a search's `facets` condition or a facets dataset's `where`, is refused 403
`field_class_not_granted` with `field`, as the items it keeps would confirm the value; the
refusal names a field and a class the caller sees in the namespace's facet rules. A
search's condition is refused where the field is hidden in a namespace whose items the
search keeps: with a source filter, one a selected source is registered in, as a mirrored
copy is masked by that namespace too. `is_null` and `not_null` in a facets dataset are
served on a hidden field, since they keep the items its `count` counts. A search's
`facet_counts` or a facets dataset's `group_by` over a person field, a hidden one too, is
refused 422 `person_grouping_denied` while a namespace the request reads denies
[person grouping](../features/namespaces-and-sharing.md#person-grouping), so masking
applies only to the grouping the namespaces allow. A refused filter on a hidden field is
checked first: its 403 leaves no `knowledge.person_grouping_refused` audit row.
`knowledge.source.list` marks a declared field hidden from the caller `masked`, so a
client can offer no filter on it. Counts whose masking cannot be read are not served: the
search answers its hits with the counts `unavailable`, as for any failed count.

Search (every path that renders a page, at another time too), fetch, list, grep, outline,
the repository docs a context pack lists, an ingestion's status, a document's datasets and
their approval, `knowledge.covering` and the documents part of a file read
(`memory.for_file` with `include_documents`: its rows, the section text it prints, the
marks of a repository document read and the sections that describe a symbol, masked
before its budget counts them), a citation check's discussion, the passage around
each quote a correction's citations are served with (cut on both sides), the title,
description and tags `knowledge.update_metadata` answers with, a draft decision's answer
and the live broker mask. A stored live result is masked again on each page read, under
the namespace each row is filed under, so a class revoked since the call that stored it is
honoured. A synthesis masks each chunk, and the line a demoting mark leads a section with,
before a model reads them, so no note or answer quotes a hidden value, and the chunks it
cites. A download serves a document's text masked, and refuses an original file whose item
holds a value of a class the caller does not read, 403 `field_class_not_granted`, as its
bytes cannot be masked. The reads that serve many items' text and mask none of it refuse
the same way: `knowledge.inspect`, `knowledge.source.inspect` (whose profile's facet rules
spell the values they derive) and the profile preview of `knowledge.source.update` in a
namespace where a class is hidden from the caller, and `knowledge.query`, and a
synthesis's calculation, which runs it, over a source's dataset whose item holds a value of
such a class, since a row can join several items. Those two refuse only over the documents the
caller reads: a deleted one, or one the label condition hides, answers 404 as an absent
one does. `insights.query` refuses a call that names `doc_sets`, or whose statement may
read the documents table, in a namespace where a class is hidden from the caller: a
statement's rows serve the documents' titles and tags, and no row is masked by the
document it came from. A statement may read the table when its text, literals and
comments included, holds `documents` in any case or a backslash: the analyst user reads no
table by a computed name (a table function or a dictionary), so a statement reads the table
only by spelling its name, and only an escape in a quoted identifier spells it otherwise.
The text is not lexed, so a quote or comment form that ClickHouse reads otherwise than a
scan (a Unicode quote, a `$` inside a name) hides nothing.
`knowledge.dedup_list`, the list and a release or purge without its confirm of
`knowledge.source.held`, and a `sample` of `knowledge.links.audit` refuse the same way
where a class of the namespace is hidden from the request, as from an admin's read run
through a bot or a trusted caller, or narrowed to an audience, that does not read it:
their answers name documents' titles, the held list the text around a value and a sample
the text around a match, and none is masked. A release or purge sent with its confirm is
not refused this way, nor are the audit's `status` and `label`, which answer no text. A
403 `field_class_not_granted` names the class and the grants that may lack it (the
caller's, that of a bot or trusted caller the read runs through and that of the audience
it is narrowed to), never which of them does. Two answers name a document whose values
they do not read: a legal hold's (each document target and each row of its document
list) and an end of an audit sample stored in another namespace than the source's. Each
gives the title as `masked` whole, beside the address, where a class is hidden from the
request in the namespace that stores the document; a hold's answer is never refused for
it.
A read of a
[tracker binding on Loom's store](../features/tracker/loom-store.md#who-reads-what)
serves no item where a class is hidden from the request in a read namespace it reads, as
its rows are projected in SQL and none is masked: the tracker op answers as for a tracker
that cannot serve, and `degraded` says `tracker: field_class_not_granted` and names the
namespace and the class as far as a note's bound holds them. Declarations or grants that
cannot be read refuse the read as for a tracker that cannot serve too, with no 503. The
binding's `health` figures are counts and are served.
A mirrored copy is masked by its namespace's declarations, a derived shadow by its
target's. Each process keeps an org's declarations as it keeps a grant map, until a
profile apply that changes them moves the org's `field_classes` watermark, and a mirror's
owner once read; the classes a grant lists come with the grant map. A read whose
declarations, mirror owners, grants or item values cannot be read answers 503
`field_classes_unavailable` (retry 5 s) and serves nothing. The answer of a write that is
stored (a metadata update, a dataset approval, a draft decision, each corrections op but
`knowledge.corrections.get`, a legal hold's `place`, `update` and `release`) is served
instead with each text it would mask, and each document title of a hold, reading `masked`
whole, and `degraded` names `field_classes_unread`, as a 503 would say the write failed. A
live leg whose rows cannot be masked reads `unavailable: reach_unverified`. Off a
collection a role that cannot be read is no admin's: a caller whose check as an admin of
the namespace cannot be verified, and a bot, a trusted caller or a person audience whose
role by its grants cannot be read, read the classes the grant maps list and never every
class, and a service account whose own grant cannot be read takes no role from its
creator. No class is written until every live replica masks
([rolling upgrades](rolling-upgrades.md), rule 777). `loom.read.masked_values` counts what
was masked, by class and surface.

The stored answer of a keyed write is replayed only to the caller it was built for, whose
key holds the subject, the pinned end user and each party the call runs through
([idempotency](../reference/http-api.md#idempotency)).

Limits, each served as it stands:

- a value the text words otherwise than the stored value, a value shorter than three
  characters (its cell is masked, its spellings in text are not), and a live leg's item
  hit, which names no field;
- an address, a link, an entity key or a report id (`knowledge.corrections.list`) that
  spells a value;
- the item a query names a value of: a class hides the value, not that the item
  matches, so restrict the namespace for a reader who must not learn that;
- the item a quote holds a value of: a citation check compares the caller's own words with
  the stored text, so its verdict and `text_sha256` confirm a quoted value as a search for
  it does;
- the same value in another record whose own facets do not hold it: another document, a
  derived summary, a memory, a report's words (`knowledge.reports.get`,
  `knowledge.reports.list`), a correction's reasons and the memory rows it proposes and
  changes, and what admins and writers wrote about a source, its card, rules and item
  descriptions and a pushed set's tag (`knowledge.catalog`, `knowledge.source.list`);
- what a write answers of its own call: the text, properties, anchors and links it sent,
  the section addresses and anchors of the marks it settled, and the note a person left
  on its writer's last draft (`knowledge.add`, `knowledge.upsert`, `knowledge.bulk_add`,
  `knowledge.delete`);
- what a source's upstream answers when the source is added, updated or checked, and the
  resources an account holds: a probe's sample, read by a namespace admin, through the
  caller's own account or from a public site a crawl reads (`knowledge.source.add`,
  `knowledge.source.update`, `knowledge.source.check`,
  `knowledge.source.worker_resources`);
- a section's hash, a hidden passage's hash and the live revision's hash a write's
  conflict answers with (`current`), which name a stretch of the stored text or all of
  it;
- a reduction of a stored live result, which groups its rows as the call that stored them
  masked them: a class revoked since that call is honoured on the result's pages, not in
  its reductions.

### Alternatives not taken for field classes

- Leaving classed items out of reads: a reader would not learn the item exists, and
  counts and searches would differ between readers. Masking keeps the item and hides the
  value.
- Storing a masked copy at write time: granted readers and admins need the values, and
  every grant change would rewrite the copies.
- Classes from token claims: a signing service could grant itself every class.
- A class per source: a field name means one thing in a namespace, so one class per field
  per namespace keeps a reader's view the same across its sources.

A namespace with a default label is served only to a request that, and under an audience
the audience too, reads every namespace the label names. Under an audience the caller
alone could read it through, it is withheld with reason `labelled_namespace`. An org admin
sets the label, and the bots a working namespace works for, after a dry run that counts who
loses reach ([default label](labels.md#default-label), [working for](labels.md#working-for));
a collection can let a group granted on it declassify its labelled rows ([declassify
role](labels.md#declassify-role)).

## Invitations

`grants.invite` gives a person a role by what an admin knows of them. An email verified
for an account (an SSO account or an `sso_links` row) is granted at once through
`grants.create`, under that account's handle. So is a login handle that owns an active
namespace of the org (an account's own, or one registered for that owner) or holds a
live grant there (a person whose tokens Loom did not mint at sign-in has no account
row), under the spelling stored for it. The answer names the subject as `grants.create`
writes it: a handle that is itself another account's verified email moves onto that
account's handle. Only a verified tie counts for an email: a row's `owner_email` and a
grant's subject are whatever their writer typed. `namespace.register`, on a server that
requires a token, names an owner by the same rule, except that an email a row is owned
under or a grant is stored under counts too, since `admin.users` lists it already, and
refuses an owner it finds nobody for
([registering a namespace](../features/namespaces-and-sharing.md#registering-a-namespace)).
A handle may count on the same fields because sign-up refuses a name a namespace is
owned under or a grant names (`self_signup.refuse_empowered`), so no account made later
takes a grant meant for it. A request with no token, which only a server with auth off
serves, grants any other person as typed: no one signs in there to accept a link. Any
other email, one plain address as sign-up checks it (a dot-atom local part of at most 64
bytes and a domain IDNA encodes, with a dot and a top-level label of two letters or more
or `xn--`, 254 bytes in all, so no list, display name or comment), gets an invitation: a
`loom.namespace_invites` row and the link `/spaces#invite=<secret>&org=…&namespace=…`.
The link is the credential. Only the secret's SHA-256 is stored, as the row's
`invite_id`, and the link works once, for seven days by default (`invite_ttl_seconds`).
The answer carries the link for the admin to pass on, and the server may also email it,
as below. An invitation is made only on an active namespace, where its link can be
accepted. With a token, any other handle is refused with 404, so a typo is never kept as
a grant for whoever signs up under that handle later.

Where sign-in is single sign-on only (`oauth_login_provider = "oidc"`), the identity
provider verifies every account's email, so an email no account holds is granted as typed
through `grants.create` instead, and reaches that person at their first sign-in. There is
no link to pass on. The address is checked as for a link: a list, a display name or a
domain without a dot is refused, since no identity provider signs anyone in as it.

For a person whose tokens Loom does not mint at sign-in (an upstream gateway's,
`loom mint-token`'s, or a trusted caller's on their behalf), a handle Loom has not seen
yet is refused, and an email gets a link too, accepted by whoever opens it signed in.
Only an admin through a grant makes one: an admin whose role there is only a token's
claim is refused, as below. `grants.create` grants either as typed, for a subject the
token's minter names. The `gateway` identity provider does not mark such a server: a
password server with sign-up off infers it too, and there a grant by email would reach
nobody.

The server sends mail when `smtp_url`, `mail_from` and `public_base_url` are set, and
only to an address an account of the namespace's org signs in with, whatever its domain.
An invitation goes to a password account's address (its `contact_email`,
`namespaces.holds_login_email`); a person granted at once by a verified email is sent a
notice that links to the page that shows the namespace: Documents for a collection,
Repositories for a code namespace, the bug board for a tracker namespace, Memories for
any other. Any other address gets no email: Loom knows no one there, and the inviter
passes the link on.

A namespace's admins whose accounts have an email are told of a new `namespace.join`
request there, or a member's request for a higher role, with a link to the page that
shows the namespace. The email is sent once the grant's claim is released.
`namespaces.login_emails` finds the account an admin's grant names, by handle or by a
verified email, and each mailbox, as the limits below fold an address, gets one email.
On a restricted namespace the email also says that the request is approved or declined
only from a token whose own role there is admin: the sign-in of an org admin or platform
admin, or a token an operator mints in the admin's name. The join counts every admin by
grant there, since each decides on such a token, and the server cannot tell which of them
signs in as an org admin: an org sign-in connection's admin group gives that role at
sign-in and stores it nowhere.
The same request again, or one made with no token, tells no one. At most four mailboxes
are asked, the first in address order (one past its limit is not replaced by the next),
one per mail thread, so no send queues behind another of the request and one request
spends a bounded share of the org's hourly mail; any other admin sees the request in the
dashboard. A request that reads the mail limits answers once its emails are sent or past
`smtp_timeout_seconds`, held to a `mail` budget of 3,000 ms.

A namespace with no live admin grant (registered by a first write, which writes no grant,
or left by an erased account's revoked grants) has no admin to decide a request. Its
requests wait on whoever the gate admits as its admin: the org's admins, the principals
who can already adopt it (`/v1/admin/namespace.adopt`), and a flat `admin` token whose
claim covers it, which `grants.approve` admits there as it does on every namespace of
that claim. `grants.pending_for_me` reads them in the same statement as the requests in
the namespaces the caller administers, one pass over the org's grants that counts each
namespace's live admins, when the caller holds `admin` or above (an org admin, a platform
admin) on a token with no per-namespace roles. The list names every request on such a
namespace that its reader can decide, so the one who can approve it is told it exists.
The statement leaves out the namespaces whose directory row is inactive or missing and,
for a claim that names namespaces, those it does not name, except where a platform admin's
own authority reaches past the claim (a `write_namespaces` claim still holds it); the
handler then keeps a request only where the gate admits the caller at admin, the same
check `grants.approve` makes, once per namespace. So every row listed is one its reader
can decide, and these rows say `has_admin: false`. The requests in the namespaces the
caller's subject administers pass the same check, since a token can hold less than its
subject: a delegated token holds no more than its creator holds now, so a service
account's token is not shown a request where the account is an admin and its creator is
not, and a token with a role map holds no more than the map names, so for it the
statement reads only the namespaces its map names at admin. A grant of the subject never
stands in for the gate. An org admin's own token of the org passes that check on every
namespace of it but a personal collection, since it administers access there
(`authz._administers_access`). For anyone else, on a restricted namespace the gate also
needs the token's own role at admin, beside the direct admin grant and the name in its
claim, so the request is listed to the sign-in of a platform admin who administers the
namespace, or to a token an operator mints at `admin` there in the name of an admin of
the namespace (`loom mint-token`), and not to the `writer` sign-in of a person who is no
org admin, which `grants.approve` refuses there too. Every delegated token (one with a
creator: a token a person makes with `loom token create`, the dashboard or
`admin/token.mint`, and a bot's token under a consent or a group consent) counts at most
`writer` as its own role on a restricted namespace (`authz.restricted_own_role`),
whatever its claim or the bot's roles say, so it never lists or decides those requests. A
namespace whose settings carry a default label, which the gate refuses to a request that
does not hold the label ([labels](labels.md#reading-a-labelled-namespace)), has its
requests listed only to a token that holds it. Rows the gate refuses are skipped by
reading further windows of at least 500 rows, at most four a poll; behind a longer run of
refused rows, older requests are not listed until that run shrinks, while one more read
past the cap takes the older requests in the caller's own namespaces and lists those the
gate admits. On a namespace with no admin, the gate keeps out another org's admins, and a
restricted namespace from everyone but an org admin of its org, who administers access
there and may know its name. So a request on a restricted namespace with no admin waits
on the org's admins as any other does. No one is emailed about a request on a namespace
with no admin: `org_admin` is a token role with no account behind it, and a platform
admin runs the deployment for every org.

A password account's address is whatever its sign-up typed, unchecked: where sign-up is
open, anyone can make an outside address count by signing up under it, and the limits
below, not membership, then bound the mail that address gets.

The server's mail is no relay for a namespace admin or a requester, whom any sign-up can
make: it sends at most 100 emails an hour per org, which more sign-ups do not multiply,
20 an hour per sender (the inviter, or the person behind a join request; a delegated
token counts as its creator) and 3 a day per mailbox (an address with its `+tag` and the
dots of its local part dropped and its domain in IDNA's ASCII form, since a provider may
ignore them; two people whose addresses differ only so share one limit), counted in
`loom.auth_attempts` across the deployment (`server.auth.attempts`). Past any limit the
invitation is still made, and its link is the inviter's to pass on; a grant is made
without its notice, and a join request waits in the dashboard untold.

`grants.accept_invite` gives the invitation's role to the signed-in caller, under the
handle they sign in with, stamped `granted_by` the invitation's maker. Only a person's
token accepts: a service account, a grant principal, a trusted caller acting for someone
(the person opens the link signed in themselves) or a token of another org is refused. A
namespace-scoped token (one with `ns_roles`) is answered 400 `IDENTITY_INCOMPLETE` at
the gate, as for every op that checks no namespace role there: the person accepts signed
in, or with a token that carries no namespace roles. Under a lease per invitation
(`grant_claims.invite_change`) it checks that the link is open, the namespace active and
the maker still an admin, and marks the invitation accepted. It answers the namespace's
kind, so the dashboard opens a collection, a repository or a tracker where a notice
links it. It grants after leaving the lease, so the grant's own claims, and an admin
grant's fan-out to a repository's branches, are never taken under it. One link never
admits two people: after a failed grant the link opens again only when no grant at or
above its role stands, so a failure after the grant row landed (a lost reply, a step
after the write) leaves it used. A higher role the caller holds already stands. Its
accepter opening the link again, as after a reply that was lost, is answered the role
they hold now, writes no grant and leaves the op's audit row, while that role is at
least the invitation's, even after an admin cancelled the used link. Once the namespace is deleted it is answered as
gone, as a first accept is. A lower role or none is answered as used: the grant failed
and the link could not be reopened, or it was lowered or revoked since. So is a retry
that lands while the first accept's grant is still being written, as the grant runs in
that request right after the spend: the server has no request deadline to tell a grant
still running from one that is gone. The dashboard sends one accept per link at a time,
so its own second press never lands there. The op keeps no stored answer
(`replays=False`), so a repeat sent with the first call's idempotency key is answered by
these rules too.

An invitation never outlasts its maker's admin. Its maker is the account the admin
rests on: the caller, or a delegated token's creator, whose live grant holds the token to
it. `grants.invite` and `grants.accept_invite` both read that account's grants as the gate
reads them (`authz.subject_grant_role`): on a collection its own, its groups' and
everyone's, there or on a collection above; elsewhere its grant, or an inheriting service
account's creator's. The maker's account must also be active and their subject not
revoked, as for a token they delegated (`delegation.creator_account_active`,
`revocation.is_revoked` at the time the link was made). Short of any of these, the link is
not made, or admits nobody; a failed read answers 503, so the dashboard keeps the link. An
admin whose token alone makes them one (a platform admin, an operator's token) holds no
grant that a later read could tell from a revoked one, so they cannot make a link: an
admin through a grant invites the person. The open invitations name each maker, and
`grants.list_invites` marks a link whose maker does not stand now `stopped`: it admits
nobody while they do not, and again if they come to stand again, as a delegated token
does; only a cutoff of the maker's tokens after the link was made ends it. It stays listed
until it is cancelled or expires.

Self sign-up makes accounts in `self_signup_org` only. On a password server, a link to a
namespace of another org is accepted by an account an operator made there.

A password account's email is never verified, which is why an email reaches one only
through an invitation: the link went to that address, and opening it proves the reader
got it. The whole link is a fragment, which a browser never sends to a server or puts in a
Referer. Namespaces in your org moves it out of the address into the tab's session
storage, where it waits until the person accepts it or closes the card, or the server
refuses it; where the browser refuses that storage, the page holds it until it reloads. It
is kept for one person and shown to no one else: the one signed in when the page took it
or, for a link taken while signed in to another org, the first account signed in to the
org it names (the page asks for that sign-in) that opens Namespaces in your org. A page
signed in to the keeper's org as anyone else drops it unread, so however the keeper left
the tab, the next account signed in there is never offered it, and a page in any third
org shows nothing.

## Consistency

Every change to a grant, a group or the tree writes a row to `loom.acl_versions` for its
org and kind (`grants`, `groups`, `collections`; `grant_cache.changed`) before it returns.
Each process polls the watermark every `LOOM_ACL_WATERMARK_POLL_SECONDS` (1 s), one
sequential statement for every change count (`sum(changes)` per org and kind; a sum only
grows, whatever merges or clocks do), and drops what that kind of change makes stale when
its count moves: the org's cached grant maps, its groups, or its tree. Grant churn in a
tenant therefore re-reads only grant maps, one statement per subject that asks, never the
tree or the group table. The poll reads at most three rows per org once merged: 3,000 rows
in 2 ms at 1,000 orgs and 30,000 rows in 10 ms at 10,000 orgs (p50 of 9), per process per
interval. So a revoke, a removed member, a move or a detach is enforced in every process,
on that server or another, within about one poll interval, and at once in the process that
made it.

A process whose last poll is older than `LOOM_ACL_WATERMARK_MAX_STALE_SECONDS` (10 s)
serves no cached grant and reads per request; a failed read then falls back only to an
entry read at the last watermark it saw. The 10 s grant-cache TTL stays as a backstop
for a watermark row that was never written, and for grant changes made by a build that
predates the table during a rolling upgrade.

Under the Postgres authority the counts are generations in `loom.cache_generations`, one row
per org and kind, which each web process hears on a session of its own instead of polling,
with the same stale bound ([storage layout](storage-layout.md#cache-generations)).

Under the Postgres authority, a search over the caller's namespaces takes the namespaces
its grants add from the cached grant maps the gate decides on; a ClickHouse-only
deployment reads them on each request. A grant revoked or made in another process
therefore changes that list when this process drops the map, not at the next request. A
revoke does so for every flat or delegated token. A new grant does so only where the gate
admits the namespace without that grant, since elsewhere the gate decides the new grant on
the same map. With auth off, which runs no gate, both do.

A collection's name, not a lookup, decides that it is one, so a namespace that already
used the `col-` prefix admits only a platform admin after the upgrade; the server logs the
active ones at boot.

A revoke of `everyone` or `public`, and a move out from under a parent granted to everyone,
also narrow what other places serve: rows written into them from this collection carry a
removal of it, which lapses with the grant, and from then on those rows reach only readers
of the collection, within the same poll interval and with no row rewritten
([lapsed removals](labels.md#lapsed-removals)). `grants.revoke` with `dry_run: true`
reports them first and changes nothing: it refuses wherever the revoke would, then lists
each place the caller reads whose rows the revoke would withhold, with their estimated
count (`withheld`, at most 200 places, `withheld_truncated` past them). The count is the
removal summary's estimate of head rows, each with its chunks, embeddings and fields, over
the place and its derived shadow, so it can include shadow rows the caller cannot read; a
place with an entry not counted yet is listed with `counted: false`, its count a lower
bound. A place the caller does not read is left out with no trace. Another subject's dry
run answers an empty list.

## Read cost

`namespace` follows `org` in every knowledge sort key, so a search over the collections
a request may read is one statement per leg with `namespace IN {readable}`, pruned on the
primary key. Rows read are bounded by the readable rows plus one granule per readable
collection, whatever the tenant's size.

Measured on ClickHouse 26.9 with `loom.chunks`' own DDL (3,072-dimension vectors), 12
chunks per collection, the readable set scattered through the sort order (p50 of 5):

| Readable collections | Tenant of 12,000 collections: rows read | p50   | Tenant of 48,000 collections: rows read | p50    |
| -------------------- | --------------------------------------- | ----- | --------------------------------------- | ------ |
| 1                    | 3,352                                   | 11 ms | 3,352                                   | 11 ms  |
| 10                   | 16,948                                  | 20 ms | 16,948                                  | 20 ms  |
| 1,000                | 145,676 (all)                           | 38 ms | 442,877                                 | 54 ms  |
| 10,000               | 145,676 (all)                           | 78 ms | 577,676                                 | 110 ms |

`LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` (10,000) caps one search; the rest come back in
`namespaces_skipped`. Smaller granules read fewer rows for a handful of collections but
were 6–8 times slower at 1,000, so the default granule stays.

A lexical or hybrid search first reads the BM25 statistics (chunk count and mean length) of
the namespaces its process has not cached yet, in one statement; each process keeps them
for a few minutes. Cold, on a tenant of 10,000 collections and 320,000 chunks (p50 of 5):

| Readable collections | Rows read | Read    | Memory  | p50   |
| -------------------- | --------- | ------- | ------- | ----- |
| 1                    | 1,675     | 0.1 MB  | 5.8 MB  | 5 ms  |
| 10                   | 16,731    | 0.7 MB  | 5.6 MB  | 8 ms  |
| 1,000                | 319,866   | 19.1 MB | 26.8 MB | 12 ms |
| 10,000               | 320,000   | 19.1 MB | 41.9 MB | 35 ms |

A watermark move re-reads only what its kind made stale, in each process, once per value
and on its next use. On the 48,000-collection tenant (5,000 users, 200 groups of 25,
84,000 grant rows; p50 of 7):

| Change   | Re-read                                        | Rows read | p50   |
| -------- | ---------------------------------------------- | --------- | ----- |
| a grant  | one subject's grant map, per subject that asks | 84,000    | 12 ms |
| a group  | the org's groups                               | 200       | 2 ms  |
| the tree | the org's tree                                 | 48,000    | 8 ms  |

Under ClickHouse-only a grant map read scans the org's grants: `loom.namespace_grants` is
ordered by namespace, not by subject, and a skip index on the subject prunes nothing at
this granule size. Under the Postgres authority it reads the subject's rows alone, on the
head's `(lower(subject), org)` index. There a group change re-reads, per principal that
asks, the groups listing that principal, on the member rows' `(org, member)` index, in
place of the org's groups, and the tree comes from its head.

## Erasure

Every document and chunk carries who wrote it and what it is: the agent, the end user,
the session it was written in (a chat, an agent run), the token's principal and the
content's class. Access never reads them; a write declares the agent, the session and a
downgraded class (`derived`, `external`, `imported`), the end user comes from the token,
and `knowledge.search` returns all of them on each hit and filters on the session and the
class. A rewrite of the same text keeps them; new text, or a new original, takes the
writer's.

A user erasure (`scope_type = user_id`) deletes every version of the documents and chunks
that user wrote in any namespace of the org (an end-user token, or a token minted with
`--read-user-id`, stamps its `user_id`), after superseding another writer's versions that
one of theirs replaced, so none reads as live again. It deletes their uploaded originals
that no other writer's live document shares (each upload by an end user is recorded in
`loom.blob_uploads`, because the document version that named it may have been replaced and
merged away since), revokes and then deletes every grant naming `user:<id>`, blanks their
id as the issuer of the grants they gave others (those grants stay) and as the maker of
their invitations, closing the open ones, removes them from every group, blanks their id
as the creator of the collections they made (the collections stay), and retires their
personal collection's directory row (`namespace.delete` and `collection.delete` refuse a
personal collection: it goes only with its user's erasure). An accept or an invitation
already past its maker check as that step runs can still write their id, as a grant's
issuer or an invitation's maker, as a `grants.create` in flight can; such a link admits
nobody, since the step revokes the user's grants first. The request ledger keeps the
user's calls for cost with their `user:<id>` subject scrubbed. A call answered to the user
has its audience scrubbed when it names them under any spelling the directory ties to
them (a read records a person audience by login handle), and keeps its caller's
identity. The user's newest-call
row is deleted. Deleting a SCIM group revokes the grants that named it, so a group made
later under the same id starts with none. Collections that hold other writers' documents
stay: Loom deletes only what its writer asked to delete. `collection.delete` purges what
its collection held (a namespace erasure that takes the rows off disk) before the
collection leaves the tree. A user-scope `erasure.export` returns the chunks and the
conversation rows (transcript turns, saved messages and threads) that user owns in the
collections its caller may read, and in the user's own personal collection. An org admin
may erase a collection's rows without reading them; a platform admin sees every
collection. Each section's read leaves out what the caller may not see before its limit,
so a hidden row never takes a visible row's place on the page.

## Namespace guides

A shared namespace is usable only when a newcomer knows its conventions: which key
prefixes mean what, what a tag marks, which rows to ignore. The rows do not say. Each
namespace therefore has a guide (`namespace.guide_*`, [namespaces and
sharing](../features/namespaces-and-sharing.md#a-namespaces-guide)): Markdown text and a
one-line summary that its writers keep current and every reader is shown.

`loom.namespace_guides` holds one row per revision, ordered by `(org, namespace,
revision)`; the highest revision is the guide, and the older ones are its history. A
save is optimistic: it names the revision it was read at, and under a deployment-wide
lease on the namespace's guide (`server.core.leases.holding`) the server compares that
with the current revision and inserts the next one only on a match. Without the lease,
two replicas inside ClickHouse's visibility lag could both find revision N current and
both write N+1. A mismatch writes nothing and returns the current guide: the agent that
lost merges its edit into that text, which it does better than a text merge on the
server would.

A save's audit row records the revision it was made from and the text's length and
SHA-256, never the text, summary or note (`Operation.audit_subject`): `loom.audit_log`
outlives an erasure. The directory's search matches a guide's summary, the one part the
org sees; matching the text would let someone who may not read the guide rebuild it a
character at a time. An end user's personal collection (`col-me-…`) takes no guide,
since only their erasure removes it and that scope does not reach the table.

A guide is the namespace's, not its writer's: it describes how the namespace's data is
laid out, as a category description or a profile schema does, and carries no `user_id`.
So a namespace erasure deletes it, and a user erasure, which follows the `user_id` of
memory rows, leaves it, with the writer's actor on the revisions they wrote. The guide
is not a place for facts about anyone: the docs and the skill send those to memory,
where the user's erasure reaches them.

The guide is shown where an agent already looks: the session-start pack, the
`namespace.browse` directory (a public row's guide summary to everyone, a private code
row's, which is listed to people who may not read it, to its members only, and a
restricted row's to no one) and `namespace.get`.
One text serves agents and people, so there is no second copy to drift.

### Alternatives not taken for guides

- **A memory row at a reserved key.** The conflict resolver, extraction, dedup and
  search would all treat a README as a fact, and a memory write has no compare-and-set.
- **Separate guides for agents and people.** Both need the same facts, and two texts
  drift apart.
- **Sections with a revision each.** Two agents editing different sections at once
  would both land, at the cost of a section API; a whole-text revision keeps the API to
  one text, and a conflict costs one merge and one retry.
- **Merging concurrent edits on the server.** A three-way merge of prose either
  conflicts on most real edits or silently produces text neither writer wrote.

## Alternatives not taken

- **An owner column on documents.** Every read path would add a row predicate, one miss
  would leak, and the column would not prune (it is not in the sort key), so a user's
  search would still read the whole tenant.
- **A personal-documents table with `user_id` in the sort key.** It fixes the cost of
  a user's own documents by building a second document store: chunking, lexical
  statistics, embedding retries and erasure twice, and documents that can never join a
  collection.
- **Saved messages as documents in the personal collection**
  (`chat/<conversation>/<message>` through `knowledge.upsert`). It needs no op of its
  own, but it serves only a chat that signs end-user tokens, so a chat that records its
  conversations would need the conversation ops anyway: two ways to save one message. A
  document gets no role or sensitivity check, and a client finds a conversation's saved
  state by listing a URI prefix. A saved message is a conversation row in both setups.
- **One namespace per tenant with row-level ACLs.** Every read filters rows one by one and
  prunes nothing, and a move or a revoke rewrites every affected chunk row.
- **An ACL key in the sort order.** A request's readable set is a union over its
  principals and differs per user; no one sort order clusters every user's union.
- **Group membership in a token claim.** A claim is fixed until the token expires, so a
  removed member keeps access for the token's life.
- **A confirmation email for every password account.** Verified emails would let a grant
  by email bind at sign-in, but every server would need mail to sign anyone up; an
  invitation works with or without mail.
- **A pending grant by email, bound at the first sign-in under that email.** A password
  sign-up names any email it likes, so whoever registered the address first would take
  the grant.
- **The invitation's secret in the query string.** It would reach access logs and Referer
  headers.
- **A list of email domains the server may mail.** It fits a company with one domain, not
  an org whose members sign in under several; the org's accounts already say who is in it.
- **Binding acceptance to the invited address.** A password account has no verified email
  to compare, so only the link can prove the address was reached.
- **Cancelling a maker's invitations when their grant is revoked.** A best-effort cascade
  would leave a link open when it fails; reading the grant at acceptance fails closed.
- **Inheritance resolved at write time.** Moving a collection would rewrite the grants of
  every descendant; resolving at check time from a cached tree costs a walk of at most
  eight parents.
- **Letting the directory row's owner decide a request on a namespace with no admin.** The
  owner of a row registered by a first write is the person whose own token wrote first, or
  nobody for a service account's token, and holds no admin grant, so they could not approve
  the request they were shown.
- **Platform admins alone deciding it.** An org run by `org_admin` tokens would have
  nobody, and the deployment's operators would become the inbox of every org's requests.
- **Refusing a request on a restricted namespace with no admin.** An org admin of the org
  decides it there as on any other namespace, and a refusal would leave a request filed
  before the last admin grant ended off every list.

## Related

- [Security](security.md): tokens, the gate, restricted namespaces.
- [Labels](labels.md): derived namespaces, the label columns, the label state and a
  namespace's label settings.
- [Identities and namespaces](../concepts/identities-and-namespaces.md).
- [Tokens and grants](../guides/tokens-and-grants.md).
- [Choose retrieval scope from the audience](../guides/audience-scoped-retrieval.md):
  what a host adds when a reply has more readers than the person who asked.
