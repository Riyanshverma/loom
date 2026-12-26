# Speaker erasure

A person's words in a meeting transcript, a Slack thread or an issue's comments sit in
documents other people also wrote in. A user or namespace erasure removes whole rows; it
cannot remove one person's turns from a shared transcript. `erasure.speaker_preview` is
the first step of that erasure: an admin names one person by email, Slack member id,
upstream account (`KIND:ID`) or the name transcripts show, and Loom answers where that
person's turns are, each upstream id it matched and the step that found it
([upstream ids and how they were found](#upstream-ids-and-how-they-were-found)), a
repository's change-history rows by the person's login and the mirrors of per-item
sources ([change history and mirrors](#change-history-and-mirrors)), what it could not
check, the names the person may appear under, the titles that name them, the documents
on legal hold, and the decisions that quote or name them at each document's head. It
changes nothing in the sources and writes its record, hashes only
([what the preview writes](#what-the-preview-writes)).
`erasure.request` with `scope_type` `speaker` then erases what the preview answered, the
decisions that quote the person in an older version of a document too, the code plane's
rows by the person's code-host logins and the person's words in each mirror
the request includes ([the erasure](#the-erasure)), and keeps the person's turns out of
every later write of those namespaces ([suppression](#suppression)). The preview names a
person and every item matched in front of the one who reads it, so a person takes it, on
the dashboard or with `loom erasure speaker preview`: MCP neither lists nor calls
`erasure.speaker_preview`, and it refuses the `speaker` scope of `erasure.export`. The
caller's side is in
[retention and erasure](../features/memory/retention-and-erasure.md#a-persons-words-and-items-across-sources).

## Who may preview

`erasure.speaker_preview` needs the writer role on the org; the handler authorizes every
namespace it names (`skip_namespace_authz`), since `namespaces` is a list:

| Request            | Admitted when                                                                                                                                                    |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| One namespace      | The caller is admin there (`authz.row_in_scope`, a grant counts), or an org admin whose org-wide view reaches it.                                                |
| Several namespaces | An org admin (`authz.org_wide_admin`) whose org-wide view reaches each of them.                                                                                  |
| `["*"]`            | An org admin. Loom searches the first 500 namespaces, by name, that hold a turn map or a discussion document, leaving out what the org-wide view does not reach. |
| A reserved name    | Never: `acl-`, `crs-` and `~derived` names are refused by name, and the namespace list of `["*"]` leaves them out in SQL (`not_reserved_sql`).                   |

The org-wide view (`server/auth/org_view.py`) is what an org admin reaches without a grant,
on a token its principal uses itself (`authz.org_wide_admin`): every
namespace but the restricted ones hidden from them (`restricted_namespaces_hidden_from`),
the repositories their reach does not cover (`repositories_hidden`) and the collections
they may not read (`sharing.readable`; a platform admin reads every collection). The
preview answers titles, addresses and turns, so an org admin who names a namespace outside
that view is refused with the words of a missing grant, "Previewing an erasure needs admin
on '{namespace}'.", the same answer as for a namespace that does not exist, and `["*"]`
leaves such namespaces out. When the restricted namespaces or the repositories cannot be
told, the view admits nothing: a named namespace the caller is not admin of is refused,
and `["*"]` answers "cannot preview '{org}': namespace classification unavailable". When
a read the view needs fails without an outage, the view is cut (a sharing read that fails
leaves only the caller's own collection): a named namespace the cut view leaves out is
refused with the same words, `["*"]` answers "cannot preview '{org}': your view of its
namespaces cannot be read yet", as it does when the org's namespace scope it searches is
cut the same way, and each refusal counts as the server's failure. A named namespace the
cut view reaches is still previewed. The erasure's own check (`erasure.request`) reads the
view without the repositories left out: deleting what the person wrote in a repository
reads none of it. It refuses a namespace a cut view leaves out in the same way, as the
server's failure.

A decision found in another namespace (a decision copied there from this namespace's
documents) is listed only when the caller administers that namespace. Otherwise it is
counted in `decisions_outside_scope`, whether it quotes or names the person, and nothing
of it is answered. Each decision found is listed once, by its judgement over its versions
([decisions version by version](#decisions-version-by-version)): among the quoting
decisions when its current version quotes the person, or with `scrub_only` when only an
earlier version or a proposal does; among the naming ones otherwise, with
`by_field` when a stored record or a proposal links the person as owner or
decision maker. Either list marks `kept` a decision another writer than the extractor
holds, which the erasure keeps whatever it asks: a quoting one without `scrub_only` keeps
its current version, which quotes the person, as written. The preview judges a decision
at the head it reads; the erasure also purges one whose quote is the person's turn in an
older version of a document it reaches (`speaker.decisions`), so the receipt's
`decisions_purged` may count decisions the preview did not list.

## How one person is matched

A turn map (`loom.discussion_turns`) stores each document's participants and speaker
turns at one revision, and its `speaker_keys`: `email:<address>`, `slack_id:<member id>`
and `name:<normalized label>` (`discussion.speaker_key`, with `discussion.normalize_name`:
NFKC, case folded, spacing collapsed). The preview builds the same keys from the
identifiers given, so the statements match by key and never parse text.

The matcher (`server/erasure/domain/speaker_match.py`) decides per document which turns
and which participants are the person's:

- A turn whose participant carries one of the person's emails matches by email.
- In a chat, a turn whose participant carries one of the person's Slack member ids
  matches by Slack ID. A meeting store's user id is never compared.
- A turn whose participant carries one of the person's upstream ids (`uid:<kind>:<id>`,
  a kind of `discussion.UID_KINDS`) matches by account.
- A turn whose label is one of the names given matches by name, unless its participant
  has an email, or a participant of that name has an email that is not the person's. Two
  people of one name are never merged by name.
- A participant with no turn (listed on the meeting, never transcribed) matches by the
  same rules and is listed as `participant_only`.

A document's `match_basis` is `email` when anything in it matched by email, else `uid`
(an upstream id the preview matched, or a keep-out entry's), else `slack_id`, else
`name_only`. Name-only matches can be other people of the same name: every surface lists
them first. Each document's `role` says what the person is to it: `participant` when no
turn of it is theirs (an attendee, a mail thread's recipient), else `spoke` in a meeting
or a chat, and in a written thread `authored` when its first turn, the body, is theirs,
else `commented`. An issue's map lists its author first and holds no body turn when the
body is empty, so its first turn is taken as the body only when that author wrote it: a
first comment by someone else never makes them the issue's author. A participant marked as
the last editor of a passage another author created (`Participant.edits_unattributed`) has
no unit of their own there: the source credits the edit to the passage's author, so the
document is not listed for that edit and is counted under `edits_unattributed`.

The Slack member ids of an email come from the workspaces the namespaces' Slack sources
read: one `auth.test` a token and one `users.lookupByEmail` a workspace and email, with
workspaces asked side by side. A token without `users:read.email`, or a workspace that did
not answer, is a line of what could not be checked, never a "no member" answer.

A transcript stored with no turn map, or with a turnless `section` map, is read back
from its `<label>: <text>` paragraphs (`speaker_text.paragraph_turn_map`) or a Meet
export's markers. Such a map has no participants, so only a name finds the person in it.

## Upstream ids and how they were found

`identifiers.upstream_ids` takes `KIND:ID` values, the id as the source writes it, at most
20: `KIND` is one of the kinds whose items key their authors by an upstream id
(`discussion.UID_KINDS`) but the chat's: `github`, `linear` and `notion`
(`speaker_match.UPSTREAM_KINDS`); a chat member id goes in `slack_user_ids`. Any other
kind is refused 422 with the kinds named. A code-host login (`github:octo`) finds the
person's change-history rows; a user id (`github:id:<n>`, `linear:<id>`, `notion:<id>`)
keys the person's turns in that kind's items (`speaker_match.keys_items`), and the request
built from the answer carries it, so the erasure and its keep-out entries key by it too. A
user id is taken as the kind's maps store it (`speaker_match.item_id`, which reads
`KindSpec.author_id_of`): a GitHub id as a plain positive number, a Linear id lower-cased,
and a Notion id lower-cased and dashed, so a UUID copied in either case, or a Notion id
without its dashes, finds the person, and `matched_ids` answers it as stored. An id that
is not one, such as `github:id:octo` or a Linear id that is no UUID, is refused 422,
since it would match no one.

Before any block, the preview resolves the person's ids (`speaker_match.resolve`), each
with its `step`:

1. `email`: a chat member id a chat map stores beside one of the person's emails on one
   participant (S8, over the namespaces searched), or a chat member id or user id a
   participant holds whose stored person identity holds one of the emails' person keys
   (S10, below).
2. `slack_id`: every member id the chat workspaces' lookup by email found, in each
   workspace; an id also stored keeps `email`. An email's stored id never hides another
   the lookup found, such as an account made again or one of another workspace.
3. `supplied`: each id given, which keeps `supplied` where an email also resolved it. A
   code-host login is always given: no map stores one beside an email, and S10 reads
   none.

`identifiers.left_out_slack_user_ids` names member ids the first two steps found that are
not the person's, such as another member's account under a reused email: they are none
of the person's ids, no `resolved` line lists them, and no names pass asks them. An id is
given or left out, never both (422). A left-out id matches no document, but a document
that stores the email beside it still matches by the email, and the erasure, keyed by the
email, removes those turns too.

S8 reads at most 100 rows a namespace, one past that bound (`LIMIT BY namespace`), so a
namespace with many ids never takes another's share. A namespace holding the row past its
bound was not read in full: none of its ids is answered, and it is left unsearched, in
`unchecked_namespaces`, rather than searched for part of the person's ids.

A participant's stored person identity (`Participant.person_keys`, and the map row's
`person_keys` column: [person identities](entity-identity.md#person-identities)) can name
the person where its own fields hold no email the request gives. So the preview keys the
person's emails (`person_identity.email_keys`, under the entity hash key, which it loads
first: a key that cannot be loaded answers 503 before any stored-id read) and S10 reads
the upstream id of every participant whose own keys meet them, each map at its latest
revision holding one: the member id of a Slack thread's or channel-day's participant, and
the store id of a participant whose `store_kind` is a code-host, tracker or wiki kind
(`discussion.UID_KINDS`). Any other participant, such as a meeting store's attendee,
answers nothing: it holds keys only from its own email, which matches it by itself. Each
id is the person's, found by the email whose key it holds: step `email`, unless the
request gives it. A chat member id is listed in `resolved` with no workspace, counted
with S8's member ids, and left out as any other found id; a user id keys every block as
one given does. Every block that answers an id S10 found records it as its person hash
(`preview_identified`: `slack_id` for a member id, `uid` for a user id), and the
confirmation adds the recorded hashes to the stored scope's member ids and upstream ids,
so the saga, the keep-out entries, a hold's release and the residue match that
participant by its own id whatever the request names. `left_out_slack_user_ids` holds chat
member ids only, and the request's `upstream_ids` do not narrow what the record adds, so a
user id S10 found is never left out: when it is another person's account (a reused email),
preview again by the person's own member ids, user ids or names without that email.

S10 reads one id past its bound of 100 a namespace, as S8 does. More than 100 accounts
of one namespace holding the person's keys means one of the emails is a shared address,
such as a team mailbox, and matching every account would erase other people's words: the
namespace is left unsearched, in `unchecked_namespaces`. Preview it again by the person's
own member ids, user ids or names without that email.

An erasure request takes at most 20 Slack member ids and 20 upstream ids
(`scopes.MAX_IDENTIFIERS`), and the request built from the answer carries every chat
member id and every other upstream id the answer matched. So the preview takes the
namespaces in name order, each while the member ids given, those its maps store beside an
email or hold on an identified participant and those its workspaces' lookups found, with
the earlier namespaces' ids, number at most 20, and so do the upstream ids given with the
user ids S10 found there and in the earlier namespaces; a namespace that would take either
past is left unsearched, in `unchecked_namespaces`, and none of its ids keys another. An
id left out does not count. The answer names no id of a namespace it left unsearched, so
leaving ids out helps only with ids it shows from the namespaces it searched; previewing
the namespaces left unsearched again checks each one whose own ids fit. A namespace that
stays unchecked on its own, such as one where an address several members share sits beside
more than 20 ids, is previewed with the person's member ids or names instead of the email,
which leaves out the documents that match only by the email.

The chat member ids key every block, wherever S8, S10 or a lookup found them: an erasure
built from the answer (`speaker_request_from_preview`, `speakerRequestFromPreview`) sends
them as `slack_user_ids`, and the erasure keys every namespace it names by each one, so a
block keyed by fewer would list less than the erasure removes. S1m, which picks the
namespaces a block reads in full, takes them all too. A block answers them in
`matched_ids` where its namespace holds a chat source or a chat document (S3m), or a map
storing one beside an email or holding one on an identified participant: every block
whose documents they may key. Each such block also lists every chat member id found from
an email in `resolved`, by email: with the workspace whose lookup found it, or with no
workspace for an id only S8 or S10 found. A request builder of an earlier release reads
only `resolved`, so it still keys the request by every id a listed document was matched
by. A code-host login given is the person's in every repository namespace searched,
answered as the change histories searched write it: a login is compared
case-insensitively, so `octo` given is answered as `Octo` where the rows write `Octo` (in
each spelling they hold), and as given where none holds it, since a keep-out entry and a
text name the login as stored. A user id, given or found by S10, keys every block, S1m
included, as an upstream id (`uid:<kind>:<id>`), and a block answers it in
`matched_ids` where its namespace holds a source of its kind or is read in full: every
block whose documents it may key. Each entry of `matched_ids` holds the id in clear beside
`id_sha256` (`person_hash(org, 'uid', '<kind>:<id>')`), and for a chat member id its
`display_names` (the labels of its turns this preview lists), its `current_name` and
`no_display_name` when it has neither. The current names come from one names pass a chat
workspace (`knowledge/app/person_directory.py`), on the workspaces the lookup by email
already answered (no second `auth.test`), with the workspace's token on its drawer's
budget (`users.info`): each workspace that a searched namespace reads is asked every chat
member id, since every block may answer each one. A workspace read only by namespaces left
unsearched is not asked, so it spends no budget and names no id. A pass that fails or runs
out of time, or a chat source whose token opens no workspace that answered (`auth.test`
failed, its budget refused the call, or its credential no longer opens), never reads as
"no name" in that source's namespace: an id with no name carries no `no_display_name`
there, and each such chat source answers `directory_unreadable` in a block that matched an
id with no name. Another namespace, whose own chat sources answered, still says when an id
has no name there. The ids find the documents their maps key: each block matches with the
chat member ids and `uid:<kind>:<id>` keys added to the person's.

`search_forms` holds every form a text may name the person by (`keep_out.forms_of`):
the emails, the ids given and matched, each chat member id's `@` forms with its display
names and current name, and the names given, each once. The ids and the forms are
answered to the requester only, who may read every item the preview lists; the preview
record, the audit row and every later record hold hashes alone.

## What could not be checked

Each namespace's `unchecked` lines name a source and a count, per reason:

| Reason                      | Means                                                                                                                                                                                                                                                                                              |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `no_participant_emails`     | Transcripts whose participant list holds no email: an email cannot find the person there. The hint says when the app lacks the participants scope.                                                                                                                                                 |
| `no_participants_stored`    | Transcripts with no participant list at all: no map yet, none kept, or a Zoom app without the participants scope, which the hint names.                                                                                                                                                            |
| `names_only`                | Meet exports, which carry names only.                                                                                                                                                                                                                                                              |
| `slack_email_scope_missing` | Slack documents of a workspace whose token may not read emails.                                                                                                                                                                                                                                    |
| `slack_unreachable`         | Slack documents of a workspace that did not answer.                                                                                                                                                                                                                                                |
| `directory_unreadable`      | A chat source whose workspace's member names could not be read (a refused or failed call, the deadline, or no workspace answered for its token), where the block matched a member id it may hold; no count.                                                                                        |
| `no_author_ids`             | A source whose items key their authors by a user id the request gives none of its kind (`KindSpec.author_id_form`, which the hint names), one whose items name them by display name alone, or a repository whose change history is read from elsewhere: no email or id given finds them; no count. |
| `edits_unattributed`        | Documents that hold only the person's edits of passages others created: the source credits each edit to the passage's author, so the erasure leaves them.                                                                                                                                          |

When nothing matched and something could not be checked (an unchecked line, a namespace
left unsearched, or a mirror line whose count the caller may not see), `leads_with_unchecked`
is true and every surface shows the lines before the empty result. Name suggestions come
from the same reads: labels of the person's strong matches that the names given lack, and
labels of the unchecked sources, the uploads among them (S4t reads an upload's missing
`source:` tag as ''), that resemble a name given or an email's local part, each with its
item count per source and a sample turn. A label whose sampled participant its map marks
as a bot or an app (`non_human`, which a chat sync sets from the workspace's member
directory) is never suggested. A suggestion matches nothing until it is added as a name.

## Change history and mirrors

A repository namespace whose entry reads its change history from the code host
(`person_rows.login_repositories`) lists the rows the person's code-host logins wrote
(`pr_history.rows_by_author`, the whole ledger, a login compared case-insensitively):
their merged changes, review comments, issues and unmerged changes by `author`, and the
read-back rows of their merged changes by `pr_number`, since a read-back row holds no
author. Each `code_rows` entry is `{repository, number, row_kind, time}`, newest first; a
block lists 1,000 and counts the rest in `code_rows_more`. Under `["*"]` the repository
namespaces in the caller's view that hold a row by the logins are searched too, counted
under the same bound as S0's; the read binds those repository namespaces, so it stays in
each table's (org, namespace) key range, and an org with none reads nothing. The same
read (`authors_by_namespace`, over the named repository namespaces otherwise) answers how
each searched namespace's rows spell the logins.

An entry whose history is read from elsewhere (another forge's API, `forgejo`, or the
mirror's git log, `git`; `person_rows.histories_elsewhere`) names its authors by that
forge's accounts or by the commits' author names, which no code-host login is, so its rows
are not searched by login. With logins given, its namespace's block answers an `unchecked`
line `no_author_ids` named by the repository, with no count; under `["*"]` each such
namespace in the caller's view is searched for that line, counted under the same bound.

Each namespace with per-item sources answers one `mirrors` line for the namespace's live
mirror, where their copies live (`mirrors.live_mirrors`, one read for every such
namespace, the first live mirror by name as the sync reads it; a source's registry row
names none): the mirror's name and the sources whose copies it holds, and the person's
live documents there (S1c) for a platform admin only. A per-item source is a mirrored one,
or one assigned to a worker and switched to `namespace` access while the copies the switch
left in the mirror wait to be retired: such sources' copies there are counted as their
retirement counts them (`source_retirements.holding_at`), one read of each mirror for all
of its such sources, and one with none left there is on no line. A namespace with no live
mirror yet holds no copy and answers no line. The line is the same whether the person has
items there or not, so it tells nobody else anything. A person erasure takes the text out
of the change-history rows ([`speaker.code_rows`](#steps)) and erases the person's words
in the copies of each mirror line its request includes, whether or not the requester can
read the mirror; a line it leaves keeps its copies, which removing the source or erasing
the namespace removes. The line names a switched source in `retiring`: the switch is
retiring its copies, which need no action.

A preview lists nothing of a mirror, so the saga reads an included mirror by what it
stores when each step runs, as it reads a scope namespace past the listed documents
([versions below the head](#versions-below-the-head)): every document any stored version
of which names the person by email, Slack id or upstream id (S6a), not only those whose
head does. A head edited or
deleted since the preview still leaves the version below it that named the person. A head
that still holds the person is rewritten and a deleted one removed for good, as in a
namespace; a document whose head no longer holds them, or that has no head, is recorded
`erased` (with `deleted` under a deleted head), and `speaker.purge_versions` purges the
versions below its head, or every row under a deleted head or none. A head, live or
deleted, that names the person by a name alone is kept, since another person may share
the name, and only the versions below it go, at a hold's release too. The mirror's line
counts each document the saga rewrote, removed or purged that way once, by its address,
though a head written since may record it again under another kind. A document no stored
version of which names the person by those keys is not read. The confirmation's stale check
compares the documents the preview listed, none of a mirror, so a change in a mirror
between the preview and the run is caught by reading it again instead: each step reads
the mirror as it then is, a mirrored source's turns apply the keep-out entries
`speaker.suppress` writes ([suppression](#suppression)), and the census reads the mirror
by every version after the last step and fails the run while a head there not held names
the person, whatever the saga recorded at its address, or a document no step recorded
still has a version that does ([census keys](#census-keys-and-recovery)).

The erasure's purges in an included mirror leave their `knowledge.document.purged` rows
under the mirror, as its purges in a namespace leave theirs under the namespace, and the
receipt counts the mirror's documents only on its line. A mirror's documents live only
there, so no row under the namespace names them. A platform admin reads those rows with
`audit.list` naming the namespace with `mirror_purges`, each answered under the
namespace with `mirror: true`, and keeps the erasure's by their `pass_id`, the erasure
id ([the mirror](document-sources.md#the-mirror)).

## Statements

Every statement is in `server/knowledge/store/speaker_matches.py` and binds speaker keys
(S10 person keys), never text but S5's pattern. Six run once for all namespaces (S0 only
for `["*"]`, S8 and S10 only with emails); the others run per namespace that may hold the
person:

| Statement | Reads                                                                                                                                                                                                                                      |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| S0        | The org's namespaces with a turn map or a discussion document, by name, never a reserved name (both legs carry `not_reserved_sql`).                                                                                                        |
| S6        | The heads of a namespace whose map names the person by email, Slack id or a name alone, by address after a given one: the saga counts those past the preview's list that name them by a name alone, and an attribution opt-out reads them. |
| S6a       | The saga's, past the listed documents and in an included mirror: the addresses a stored map of which, any revision's at its latest version, names the person by email, Slack id or upstream id.                                            |
| S1m       | Which of the namespaces have a map naming one of the person's keys.                                                                                                                                                                        |
| S3m       | Per namespace and source, the documents that cannot be checked, by reason.                                                                                                                                                                 |
| S5m       | Per namespace, the live discussion titles and topics holding a token sequence of a name given or an email's local part.                                                                                                                    |
| S1, S1d   | The live and the deleted turn-mapped heads whose map at the head's revision names a key: a match at an older revision is not listed.                                                                                                       |
| S1c, S1dc | How many heads S1 or S1d holds in all, read only when its list of 1,001 is full.                                                                                                                                                           |
| S2        | With names given, the heads no map places, read back from their text.                                                                                                                                                                      |
| S4t       | With a source that cannot be checked, its 500 most common labels, from the turn maps' speaker keys alone.                                                                                                                                  |
| S4        | The item counts of the labels kept for the suggestions, each with a sample document where the label speaks, not only attends.                                                                                                              |
| S5        | The titles naming a suggested label.                                                                                                                                                                                                       |
| S7        | Under the Postgres memory authority, the map keys of heads ClickHouse is still owed.                                                                                                                                                       |
| S8        | The member ids the chat maps store beside one of the person's emails on one participant, each map at its latest revision naming one, 100 rows a namespace and one more.                                                                    |
| S9        | The saga's: the rows and chunks below each head of a page of addresses, sized from `content.size` first, the text read only for the rows within the page's bound.                                                                          |
| S10       | The member ids and user ids of the participants whose stored person identity holds one of the person's keys, each map at its latest revision holding one, 100 ids a namespace and one more.                                                |

The change-history reads are in `server/code/store/index/pr_history.py`: `rows_by_author`
and `authors_by_namespace` bind the logins and the namespaces and read each table's live
rows with `FINAL`.

S4t reads only the speaker keys and the heads' tags, since it runs over every map of a
namespace. S4 reads the turn labels for its sample, but only of the maps that hold one of
the few labels kept, and keeps only those labels, so its memory grows with the labels
kept. A kept label can still sit in most maps of a namespace, such as the person's own
label in a daily meeting: S4 then reads the turn labels of those maps.

S5 and S5m match a title by whole words: one re2 pattern (`title_pattern`) holds a
needle's words as consecutive words of the title, case ignored, the way
`text_names_person` splits words. A needle inside a longer word ("ana" in "Management")
is no match, so the 200 titles a namespace answers are titles that name the person. The
needles are `normalize_name` words, so the title is matched in NFKC with ß as "ss":
"Anna Weiß" names the title "1:1 Anna Weiss", and full-width letters read as their plain
forms.

Under the Postgres memory authority a head can be committed in Postgres before its
ClickHouse row lands. The preview reads the namespace's owed heads (one Postgres
statement, `documents.heads_owed_in`), then S7 for their maps at those revisions, so a
head that matches is listed at its committed revision, live or deleted. A namespace with
more than 1,000 owed heads is not read in part: it is answered in
`unchecked_namespaces`.

## Bounds

One call holds at most 4 namespace blocks at once, each reading pages of 20 documents, so
memory stays bounded whatever the namespaces hold. One 20-second deadline covers the call:
the chat lookups by email and the names passes end within its first 10 seconds (each Slack
call bounded by the time left), no block starts after it, and a namespace left is answered
in `unchecked_namespaces`, never dropped. The mirror lines count the copies worker
sources at namespace access left in at most 200 mirrors, in namespace order
(`MAX_MIRRORS_COUNTED`), 4 at once, each in one ClickHouse statement for every 500 such
sources it holds and, under the Postgres memory authority, one Postgres statement before
them; a namespace whose mirror is past them is answered in `unchecked_namespaces`, and one
previewed alone is always counted. S8 answers at most 100 (id, email) rows and S10 100
ids a namespace: past S10's, one of the person's emails is a shared address, whose
accounts are other people's, and the namespace is answered in `unchecked_namespaces`
([upstream ids](#upstream-ids-and-how-they-were-found)). A namespace lists at most 1,000
live and 1,000 deleted documents, and counts the rest in `documents_more`: every head past
the list whose map names one of the person's keys (S1c), not only the one S1 read past it.
At most 200 titles and 500 decisions of each kind, and 1,000 change-history rows (the rest
counted in `code_rows_more`). `["*"]` runs S0 over the caller's org-wide view
(`every_namespace_scope`: no restricted namespace it may not read, no collection it may
not read, no mirror) with a limit one past `erasure_preview_org_max_namespaces` (100,000
by default, 10,000 to 1,000,000), a live setting of the platform admin. More rows refuse
the preview 422 `preview_org_too_large`, naming and counting none of them, since the count
of a view's namespaces is itself something the caller may not be meant to learn; the
message names the setting and `namespace.list`, and previews of named namespaces, 500 a
call, reach every one. The dashboard answers the refusal with its own line and opens the
Chosen namespaces picker, and `loom erasure speaker preview --unchecked-from FILE`
previews the next 500 namespaces a saved preview did not check, its saved file listing the
rest.

## Legal holds

Each listed document reads the namespace's active holds once and the head's every
`source:` tag ([legal holds](legal-holds.md#what-a-hold-covers)), so a document is
`on_hold` with the holds that cover it, `H-7`, whichever of its sources a hold names, a
deleted head included. When the holds cannot be read the preview answers 503
`HOLDS_UNREADABLE`: it never lists a held document as erasable, nor labels a document
added from the identifier search without its holds.

## The preview's hash and its changes

`turn_sha256` hashes a turn's speaker and its words, spacing and case ignored, so a
re-sync that only reflows text keeps it. `preview_sha256` hashes each answered namespace's
part: per document, the selected labels' name hashes and the selected turns' hashes,
whatever their order. The confirmation computes the same parts from the preview's record,
one namespace at a time. A `selection` from an earlier answer narrows each document it
names to the matched labels it names (`[]` leaves the document out); a document it does
not name erases every label matched in it. The person's turns that carry no label, such as
a Notion page's blocks, and a participant entry of theirs with no name and no turn are
matched under the label `(unnamed)` (`speaker_match.UNNAMED`), so every listed document
has a label to select. The CLI and the dashboard send only the documents the admin
narrowed, each with the names added since, so a name added from a suggestion is selected
wherever it matches. `earlier` with `earlier_revisions` make the answer's `changes` say
what moved in the sources since: turns of the person that changed, new turns by them,
threads or transcripts with new turns by others only, new documents that match, and
documents deleted. A live document still at the revision the earlier answer read has no
line, listed or not: a turn matched or selected only now, or the document left off the
list, comes from the request (its identifiers, its selection, the list's cap). In a
document that moved, a turn selected only now is new when the earlier answer selected
turns of its label that are still there; any other, such as the turn of a name added
since, is only said to be selected. The turns a selection leaves out are never compared,
so a moved document that holds some is only said to have changed. A namespace whose
`earlier` or `selection` names no document is searched as if neither named it.

## What the preview writes

Each page of a namespace block hands its rows of the preview record to one writer, which
inserts them before the answer, in `loom.speaker_erasure_items` under the answer's
`preview_id`, in ClickHouse only: a preview has no ledger row, which every Postgres row of
the table references. The writer inserts once 1,000 rows or 8 MiB of values wait, and no
insert carries more than either, so an org-wide preview of many small namespaces makes a
few inserts. A block holds one page of document rows and one entry per decision found,
which it hands the writer at its end, and one entry per derived row found, with the start
of its text and its sources, until every block has ended: only then is a row's state
known. Every row carries one `requested_at`, so the table's 90-day TTL ends the record
whole. One `preview_namespace` row marks each namespace answered, so a namespace answered
with nothing listed is told from one the record does not hold, and its value holds that
stamp. One `preview_doc` row per listed document holds its revision, whether it is deleted
or held, the name hashes of every label matched, and per selected turn its hash, its
identity (`passage_identity`: the first 16 hex characters of the SHA-256 of the turn's
link, else a meeting turn's recording file and start offset, else its time, else `body`
for a written item's body; '' for none) and its label's name hash (`selection_hash`). One
`preview_runs` row per listed document with the person's words holds `runs`: keyed hashes
(`quote_run_hashes`, salted by the org) of each run of the person's words a decision is
matched on, never text, and `by_turn`, each selected turn's runs as indexes into `runs`.
They are rows of their own because they outweigh the rest and a confirmation reads them
only for a passage gone from its document; `speaker.derived` reads them, those of the
turns under the labels the request erases, to judge a derived row whose source lost a
passage since. One `preview_derived` row per decision found holds its key, whether it
`quotes` or only `names` the person, its state (`listed`, `past_cap` or `outside` the
caller's reach) and the documents it was found from; one per derived document, memory or
shadow row found, in each block that found it, holds the same with its kind, the namespace
that stores it, the (namespace, address) pairs of the items it records as its sources, and
the state `hidden` for a row in the erasure's reach the caller may not read, `per_item`
for a per-item row the request's per-item check does not admit
([per-item rows](#per-item-rows)), or `kept` for a row that neither quotes their words in
its sources nor names them ([derived rows](#derived-rows)). One `preview_doc` row in the
state `mirror` (the state alone), and one `preview_runs` row with the keyed runs of their
words there (`runs` alone), per copy of the person's behind a mirror line in reach that
the preview matched, filed under the mirror's name, which no marker covers and no answer,
hash or export reads ([per-item rows](#per-item-rows)). One `preview_ids` row per
namespace that matched an upstream id holds each id's kind, `id_sha256` and step, which
the erasure's receipt lists. One `preview_identified` row per upstream id S10 found, in
each block that answers it, holds the id's person hash and its kind (`slack_id` for a chat
member id, `uid` for a user id), never the id. One `preview_person` row and one
`preview_added` row per row the requester added hold what the
[identifier search](#rows-added-from-the-identifier-search) found.

The op also writes its audit row. The row keeps the namespaces, the count of each identifier
kind (`upstream_ids` among them), the documents listed, the preview's hash and
`person_sha256`: each identifier as
`sha256("loom-person:v1:" + org + ":" + speaker key)`, salted by the org and a version
string and never by a deployment secret, so rotating a secret cannot change what a later
step compares. The default audit subject keeps each identifier as its length alone, which
no later step can compare, so the op sets its own.
The answer names the person (emails, sample turns, titles), so the op keeps no replay
(`replays=False`): a replay in `loom.idempotency` would outlive any erasure.

## The erasure

A speaker scope is a new scope, not a user or namespace erasure narrowed: those delete
whole rows, while this one rewrites shared documents, keeps their other speakers, and
must keep the person out of later syncs, which no row deletion can. Its own tables carry
what no other scope needs: the suppression entries and the write-ahead lists.

`erasure.request` takes the scope in its request form, the JSON the SDK's
`speaker_request_from_preview` and the dashboard's `speakerRequestFromPreview` build from
a preview answer (one shared fixture keeps the two equal): the preview's `preview_id`, the
namespaces checked, the identifiers (each upstream id the answer matched other than a chat
member id in `upstream_ids`), the selection's edits only (each listed document left out,
`[]`, or with names deselected; at most 5,000), a `keep` or `retitle` choice per title,
`mirrors` (each mirror line's code -> `include` or `leave`; the builders include every
line the admin does not leave, and a line not named is left), and whether to also delete
the decisions that only name the person and to retitle later meetings. Every other
document the record lists is erased with every name matched in it, so the body stays the
same size however many documents hold the person. A `preview_turns` key is accepted, never
read, and named in `ignored_args`. A request with no `preview_id`, which only a client
older than the server builds, answers `PRECONDITION_FAILED` `preview_stale` with a message
that says to reload the dashboard or upgrade the CLI or SDK, then preview again. No
namespace may already keep `erasure_keep_out_max_entries` people out (`suppressions_full`,
with `namespace` and `setting`). Both are checked before anything is read. The server then
reads each namespace's record once, with its selected documents. A record that holds none
of the namespaces answers `PRECONDITION_FAILED` `preview_stale`, naming the documents the
selection edits: one an earlier release took, or one more than 89 days old, whose marker
stamp leaves the saga less than a day to copy it before the TTL. A record that holds only
some, an edit of a document the record does not list, or a `preview_sha256` that is not
the hash of the record with this selection answers `VALIDATION_FAILED` `preview_mismatch`,
as does a `mirrors` code that is not the live mirror of one of the namespaces. The ids
the record holds from S10 (`preview_identified`, in any of the namespaces, none once the
record is too old to confirm, at most 21 of each kind read in one decision read) join the
request's of their kind, and each kind is at most 20 (`VALIDATION_FAILED` past it,
checked before any namespace's record is read, which only a request that adds ids of its
own reaches). Each previewed passage of the person in a selected document, matched with
those ids too, is then judged against the
document's head (live, else deleted) alone (`speaker_match.on_head`, by the passage's
identity and its recorded runs, never by a revision number or by who made the change). A
passage the head no longer holds refuses nothing, so the confirmation reads no copy; the
saga's rewrite judges it against the copies below the head (`speaker_match.gone`):

| Finding           | When                                                                                                                      | Answer                                                      |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| `kept`            | The person's turn is in the head unchanged.                                                                               | Erased as the head reads at the confirmation.               |
| `changed`         | The person's turn of the passage's identity holds other words, or a passage with no identity is gone.                     | `PRECONDITION_FAILED` `preview_stale`, naming the document. |
| `moved`           | The passage is gone and another author's turn in the head holds one of its runs.                                          | `PRECONDITION_FAILED` `preview_stale`, naming the document. |
| `erased`          | The passage is gone, and a revision below the head or a deleted head still holds one of its runs, or a copy was not read. | Refuses nothing; the saga purges every version.             |
| `already_removed` | The passage is gone and no copy holds a run of it.                                                                        | Refuses nothing; the receipt counts it.                     |

A passage shorter than a run counts as held where any copy holds text. The read below a
head (S9) takes at most 64 rows an address and the whole characters within a row's first
1,000,000 bytes, and adds up the rows' byte lengths from `content.size` before it reads
any text, so it reads the text of a page of 20 addresses only up to 8,000,000 bytes; a
read that stopped short counts as held. It runs as a decision statement, with the query
condition cache off, as do the saga's reads of the passages the preview recorded for those
addresses, and the saga hashes the text it read away from the event loop, a window at a
time, until every run of the address's passages is found. A
change to other people's turns, a reply or another author's edit, never refuses: the
document is erased as it reads at the confirmation. The ledger stores the scope hashed
(`speaker:v1`: each identifier as `person_hash`, the recorded id hashes added to the
request's of their kind, the narrowed labels as name hashes), and a requester who is the
person, by an id the request names or a member id the record adds, as `person:<hash>`.
Every request then waits until every live replica runs migration 445
(`scopes.PERSON_DECISION_MIGRATION`), which implies 392
(`scopes.UNNAMED_LABEL_MIGRATION`), 380 (`scopes.SCOPE_VERSIONS_MIGRATION`), 371
(`scopes.MIRROR_VERSIONS_MIGRATION`) and 327 (`scopes.PERSON_SOURCES_MIGRATION`), and
answers 503 `OVERLOADED`, reason `rollout_incomplete`, until then, having written nothing
([rolling upgrade](#rolling-upgrade)). The request's audit row names the person as the
ledger stores them: its counts and `person_sha256` hold the recorded ids beside the
request's, and its requester is the stored one. The request answers `in_progress` at
once: the saga runs detached, and `erasure.status` follows it.

Who may erase is who may preview: admin on the one namespace named, or an org admin for
several. Status and list show a speaker saga by one rule (`speaker_authz.saga_view`):
to a caller who administers at least one of its namespaces, or one where it erased or
scrubbed a decision or derived row (its receipt's `reached_namespaces`), org admins
included, and whose view reaches every namespace of its scope. A restricted namespace
hidden from the caller, or a collection the caller may not read, hides the saga from an
org admin too. A person receipt answers `reached_namespaces`: the namespaces its scope
names, and each other one where it erased or scrubbed a decision or derived row
(`detail.reached`), the second kind only as the reader's view shows it and never a
mirror's name. A status read reads that view once, after the admin test passed
(`speaker_authz.saga_view`), for who reads the saga and for these namespaces.
Every person receipt also carries `user_erasure_sentence`
(`scope_sentences.USER_ERASURE_SENTENCE`), what a user erasure erases, which no person
erasure does; `erasure.list` answers the same bytes, which the dashboard's user erasure
shows before it asks for confirmation. Its `owner_notices` name each table or push source
whose copies it reached, as the reader's view shows the source's namespace, with how its
owner was told ([owner-managed copies](source-governance.md#owner-managed-copies)).

While the view cannot be told, or a read it needs failed and cut it (a restricted
namespace's grant, the service-account registry, a repository's check or the caller's
shares), it shows no speaker saga: `erasure.status` answers as for an unknown id,
`erasure.list` lists none, and a cut view's answer counts as the server's failure. An
org-wide admin's list lists no saga at all while the restricted namespaces or the
repository registry cannot be read, and its status serves no speaker saga then. A `*`
claim that is no org admin's gets no saga of any type from `erasure.list` while its
shares cannot be read, since the collections it reads filter its namespace sagas. A
flat token's list reads its shares once, for its namespaces and its speaker sagas alike.
A scoped or delegated token's namespaces are its grants, to which the namespace
resolver adds no shared collection, so its list reads the shares only for its speaker
sagas.

The list's SQL reads a stored scope's namespaces through the parser's checks of the
parts it reads (`scopes.SPEAKER_SCOPE_NAMESPACES`): the scope is a JSON object, its `v`
is `speaker:v1` when present, its top-level keys and identifier kinds are ones the
parser knows, and it names 1 to 500 namespaces, each a string neither empty nor `*`. A
later build that changes what a scope holds below those parts bumps `v`
([rolling upgrades](rolling-upgrades.md), rule 695); the rest of a scope Loom writes
through the parser. The list's filter terms share one parse of a scope, and its columns,
the namespaces and identifier counts, another; its admin term also reads the
namespaces a saga reached (`ledger.REACHED_NAMESPACES`). A filter with no admin term, as an
org-wide admin's, makes no parse: its view reads the namespaces a scope holds by path
(`scopes.SPEAKER_SCOPE_HELD_BY_PATH`), and its `person_email` term the emails
(`scopes.SPEAKER_SCOPE_EMAILS_BY_PATH`), so the filter copies none of the scope's
values. `erasure.list` with `person_email` finds the speaker sagas of one person by the
email's hash; the ledger holds no email.

A scope that fails those checks, as a scope a later build wrote with a key or an
identifier kind this build does not know fails them, is shown to no namespace admin.
Both ops show it to an org-wide admin, as `{}`, by the namespaces its `namespaces` key
holds (`scopes.SPEAKER_SCOPE_HELD_BY_PATH` in the list, `held_speaker_namespaces` in
status), when its view reaches every one of them. When that key is no non-empty array of
strings, none empty or `*` (a bare name, or a list holding `*`, `''` or a number), there
is nothing to check against the view: the scope is shown only through a view that hides
nothing, no restricted namespace and no collection, as a platform admin's view with
every restricted namespace's grant is.

### Steps

| Step                     | Does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `speaker.suppress`       | Writes one suppression entry per namespace (`entry_id` from the erasure id and the namespace, so a resume writes the same one), its decision reach the namespaces named and the mirrors included, or every namespace for an org admin's erasure, then waits for every sync turn that read the entries before they existed: it reads each source's turn lease holder and waits until that holder's turn ends, for at most the longest sync pass plus the lease's TTL.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `speaker.decisions`      | Records, then judges version by version ([decisions version by version](#decisions-version-by-version)) and purges with every version and copy, each decision in reach whose current version quotes the person (and that names them, when asked), and removes the person from each one it keeps: the namespaces named, or every namespace for an org admin's erasure, the decisions mined from the included mirrors' copies, and the decisions read back from the descriptions of the changes the person's logins authored, which `speaker.code_rows` strips. It reads the documents `speaker.rewrite` reads, past the listed ones every document any stored version of which names the person (S6a), and judges a decision mined from a version below a document's head, or from any version of one with no head, by the person's turns in the stored map of the revision its edge cites, whether or not the head still holds them, since `speaker.purge_versions` purges that version: a turn there is the person's under a label the selection keeps, or tied to their email, upstream id or Slack id under any label but one the preview showed there and the narrowing dropped, in a narrowed document too, never by a name alone the preview did not show. A decision found, mined late or read back outside the reach stays, and the receipt counts it once (`decisions_outside_scope`, from its `decision_outside` item), at least what an earlier run reported, a run the census reopens included. It reads the preview record's decisions that quote the runs it recorded for their erased sources, and those earlier erasures left that its reach holds ([copies left outside](#copies-left-outside)), and records the decisions it leaves outside its reach for a later preview. The cached answers of those namespaces go with them. A key the purge does not confirm within its wait leaves the step to run again over the recorded keys.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `speaker.derived`        | Judges each derived document, memory and shadow row the preview recorded, and each earlier erasures left that its reach holds, against the person's words in its erased sources, records the decision, then erases the rows that quote the person with every version and scrubs the kept rows' earlier versions that do ([derived rows](#derived-rows)). It records the rows it leaves outside its reach for a later preview. The cached answers of each namespace where it erased or scrubbed a row go with them.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `speaker.added`          | Erases each row the requester added from the identifier search that the erasure keeps, by its label and kind, each recorded before its write ([rows added from the identifier search](#rows-added-from-the-identifier-search)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `speaker.entities`       | Deletes the person's entity records in reach, found by the person keys of the scope's emails, the records one hop joins to them, their alias rows, the pair rows naming them and the mention links naming one of their addresses with their target checks, the records last ([entity identity](entity-identity.md#erasure)): every namespace for an org admin's erasure, the namespaces named and the mirrors included otherwise. A scope with no email reads nothing. It records nothing: each run plans again from the records. A legal hold does not keep a held document's mention links of the person ([legal holds](legal-holds.md#erasures-and-legal-holds)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `speaker.rewrite`        | Rewrites each found document's head without the person's turns, participants and the titles that name them, through the knowledge write funnel (`handle_knowledge_upsert` with no expected revision, refused when the document was written since the version read, then planned once more over the new head; when the new head has nothing to change, the head read is recorded again with no turn removed, so a decision mined late from the new head, which stays, is not purged, the versions below the new head go, and the receipt counts the document under `documents_rewritten` with no turn removed, in a mirror on its line too; after the live pages of each scope namespace, before the notes are retitled, and after the pages of each included mirror, a pass over the recorded documents records the same way each whose live head is the revision just above its record, has nothing to change and holds a turn whose label and words the record names as removed, which covers a step that stopped before the second record, a second rewrite that met another source write and a source write after a rewrite refused for a leak, whether or not a page still finds the document; the rewrite of the revision recorded holds such a turn only when a turn it keeps, such as a namesake's, shares both with one it removed, and then the receipt counts no turn removed or title rewritten for that document and the census no longer counts a removed turn a source writes back into it); removes deleted documents for good; retitles the `document` exclusion rule notes that name them. Before a page's writes it records and purges the decisions mined since `speaker.decisions` ran from the current text of each document it rewrites, and before it records a document `erased` those mined from the versions the document leaves. Past the listed documents, each scope namespace, and each mirror the request includes, of which a preview lists nothing, is read by strong matches alone: every document any stored version of which names the person (S6a), each recorded `erased` whose head no longer holds them, names them by a name alone or that has no head ([versions below the head](#versions-below-the-head)). Each listed document whose head no longer holds a selected turn of the person, or that has no head, is recorded `already_removed` when no copy holds a passage of the person the preview showed, else `erased`. Under the Postgres authority the step fails with `SpeakerHeadsUnpublished`, before it records a listed document as gone or for removal, while that document's head is at a version ClickHouse does not hold; `loom reconcile --restored clickhouse --point <time> --apply` publishes the head or, for a document whose privacy removal is purged, `loom reconcile --restored postgres --point <time> --apply` deletes it, and the erasure completes when the recovery worker runs it again. |
| `speaker.code_rows`      | Writes each of the code plane's rows by the person's code-host logins in the scope's namespaces whose history is read from the code host (`person_rows.login_repositories`, the ones a preview lists) again without its text, under a newer version with every other column kept, then deletes every version that still holds text (`speaker_code_rows.strip_text_rows`): a change's title, description excerpt and lexemes, a review comment's body, an issue's title, and a read-back row's title, body and claimed blocks. A read-back row names no author, so its rows are those of the changes the logins authored, read 1,000 numbers at a time. The logins are found again from the rows whose author hashes to a stored upstream id. Run again, it finds nothing left.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `speaker.receipts`       | Deletes the read receipts in both stores and scrubs the ledger rows that name the person as the person read for or the audience by an identifier that is no Loom user id and name no Loom user id in any role, and deletes the person's hourly spend rollup rows: in the scope's namespaces and every mirror they have had ([read receipts](read-receipts.md#erasure)). Its spellings are the person's `unmapped:<id>` values and addresses found in those rows, less each address that names a Loom principal; a check that cannot be read fails the step before any statement. It records nothing: each run reads the rows again.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `speaker.purge_versions` | Purges every version below each rewritten head, every version of each removed document, and every version of each document recorded `erased` (below its head, every row of an address with no head, and the deleted document recorded removed for good while it is still the head), in the scope's namespaces and the included mirrors (`purge_documents`, `purge_cause` `erasure`). A document written since at an address recorded `erased` stays and only the rows below it go: a privacy removal there would take the new head, and the erasure's one record of the address would no longer name the document recorded. So each removal names the document its step read at the head (`remove_deleted`), and `privacy_remove` leaves an address whose head is another document by then: the purge takes the rows below the new head instead, for an address recorded `deleted` as well while no record names the document recorded. An address recorded `document` or `deleted` since it was recorded `erased` is purged under that record. A head's `knowledge.document.purged` row adds `older_versions: true`, since the document stays; a removed document's row does not. Before each page's purge, the decisions mined from the versions it takes that quote the person, judged by their turns in the map of the revision each edge cites as `speaker.decisions` judges them, are recorded and purged, whichever step or build recorded the document: the maps that tell them go with the versions. `decisions_purged` then counts every decision the saga recorded but those stored in an included mirror, which count on its line, and `decisions_outside_scope` every one it found outside the reach, once each (its `decision_outside` items). The step reads these counts, the document counts and a mirror's line again from the saga's items, which end 90 days after the request, so each is at least what an earlier run reported: once the items end, what a run reads is a floor, not a total.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `source_owner.capture`   | Records one notice for each table or push source whose copies the run recorded rewriting or removing, by the source each copy address names, with the channel that tells its owner ([owner-managed copies](source-governance.md#owner-managed-copies)). A run again keeps what the first run recorded.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `source_owner.notify`    | Sends each pending notice: enqueues the owner webhook's `source.erasure_notice` once every process sends it as one, or else leaves it for the recovery pass ([rolling upgrades](rolling-upgrades.md), rule 852), or emails the account that assigned the source. A notice with no channel is recorded failed, and the saga goes on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `verify.residue`         | Waits until two source claims have passed since the entries were written, and for the sync turns again, then counts what is left per census key.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

The rewrite sends no expected revision because a plan that only takes the person off the
participants leaves the text unchanged, and a guarded write of the same text stores
nothing; `read_version` still refuses a write over a newer one. An answer that stored
nothing is taken as a moved head: the head is read again and planned anew, once.

Under the Postgres authority a removal the privacy removal funnel refuses over a head at a
version ClickHouse does not hold fails its step with `SpeakerHeadsUnpublished`, as
`speaker.rewrite` fails before it records a listed document: `speaker.derived` and
`speaker.added` for a document they erase whole, `speaker.purge_versions` for a deleted
document it removes for good, each of the three also for a restored head its purge deletes
again, and `speaker.rewrite` for a deleted document it removes for good when the head is
written after its own check. The ledger's `failure_reason` and the `erasure.failed` audit
row name the step and that kind, and the server log counts the documents and names their
namespace. The same reconcile publishes or deletes the head, and the erasure completes
when the recovery worker runs it again, or `loom erasure-re-verify --id <id> --resume`
does once recovery has stopped retrying it.

`speaker.suppress` first copies the preview record under the erasure's id, so the ledger
row covers it under either authority and every step reads it as the saga's own. It reads
the record a page at a time, one kind of row after another (the run hashes 20 rows a
read), and the markers that say whether it copies a namespace, with the query condition
cache off ([decision statements](clickhouse.md#decision-statements)): a short page would
end that kind's copy. It inserts through the same bounds as the writer, across namespaces.
Merges remove a record past its TTL part by part, so a namespace's record is copied only
while its marker stamp is more than an hour from the TTL, when no row of it is gone. Each
namespace's marker is copied last, in the insert of its other rows or a later one, so a
saga that holds the marker holds the namespace's whole record. A namespace that neither a
record young enough nor the saga's copy holds fails the step `PRECONDITION_FAILED`
`preview_stale` before any entry or write: the saga would otherwise erase only the edits
there, or miss the documents whose rows a merge removed, and report success. A namespace's
selection is the record's documents with every name matched, overlaid by the stored edits;
a scope an earlier build stored, with no `preview_id`, holds every selected document in
its selection and copies nothing. Before a write, `speaker.decisions` and
`speaker.rewrite` record what they are about to change in `loom.speaker_erasure_items`
(the address and revision read, the removed turns' hashes, decision keys): ClickHouse
and, under the Postgres authority, Postgres too, read as the union. A resume reads the
items back and acts on exactly what was recorded, and a replay after a restore of either
store finds the lists in the other. `speaker.purge_versions` purges below the recorded
heads. `speaker.receipts` records nothing: the receipts step finds its rows again on each
run.

No count of the person's items refuses a request or stops a saga. Every list is read a
page at a time in (namespace, address) order: the recorded items 1,000 a read (both
stores, merged, an item one store lacks written back to it), the documents a step loads
20 at a time, the selected ones first, then the heads ClickHouse is still owed, then
every address past the listed documents any stored version of which names the person by
email, Slack id or upstream id, S6a by address 1,000 a read. Each page is recorded
before its writes, so a resume continues over the record. Decision keys are purged 1,000
recorded keys a batch, and the census reads them in the same batches.

The renderer (`speaker_text.remove_turns`) replaces each removed turn with a placeholder
paragraph, drops the person from the participants and the turn map, and gives a title
that names them `Meeting · <start> UTC`. A page a source quoted after the item's text
([quoted pages](document-sources.md#quoted-pages)) goes with the person's turns when
only they linked it: the renderer cuts the block of each page whose link the person's
turns held and the turns left do not, with the header line that repeats the URL, and the
write stores the sections left, so neither the link the person wrote nor the page it
pulled in outlives their words. A page no turn linked before the rewrite, a block an
edit left under its header, stays. The check that refuses a rewrite still holding a run
of a removed turn's words reads the item's own text alone: a page a kept turn links
holds its host's words, even where the person quoted them. A Slack channel's name is
never rewritten: Slack owns it. A held document is listed and left: its wait row has the
hold's release erase it
([legal holds and release](#legal-holds-and-release)). When the head written since still
has something to change, the rewrite's second try reads the holds and that head's source
tags again, and lists and leaves a head a hold covers the same way.

### Versions below the head

A preview lists the documents whose head names the person (S1, S1d). A document whose
head stopped naming them before the preview, edited or deleted at its source, is not
listed, though the versions below its head may still hold their turns. So the saga reads
each scope namespace past the listed documents, as it reads an included mirror, by what
it stores when each step runs: every document any stored version of which names the
person by email, Slack id or upstream id (S6a). A document the request left out is never
read. A head that holds the person is rewritten and a deleted one removed for good; a
document whose head no longer holds them, names them by a name alone, or has no head is
recorded `erased` (with `deleted` under a deleted head that does not name them by a name
alone), and `speaker.purge_versions` purges the versions below its head, or every row
under a deleted head or none. The receipt counts it in `copies_purged`, a mirror's on its
line. A version that names the person by a name alone finds nothing, since another person
may share the name, and a head that names them so is kept. `speaker.decisions` reads the
same documents and judges a decision mined from a version below the head by the person's
turns in that version's map. The census reads them again after the last step and counts a
document no step recorded (`loom.discussion_turns`), which reopens `speaker.rewrite`, never
`speaker.decisions`. So `speaker.rewrite` judges the decisions mined from the versions a
document leaves before it records the document `erased`, and `speaker.purge_versions`
those mined from the versions it is about to take before each purge, each recording and
purging them as `speaker.decisions` does: a document a reopened rewrite finds, or one a
build that judged at the heads alone recorded, has its decisions judged before the maps
that tell them go. Every read that judges those decisions, and every read of
`speaker.decisions` in a namespace, runs with the query condition cache off
(`ch.decision_reads()`, [decision statements](clickhouse.md#decision-statements)): a short
answer there would leave a decision that quotes the person. A held document so found keeps
its versions until its hold is released, and the release judges it as the saga did: a head
the saga recorded `erased` that names the person by a name alone stays, and the decisions
mined from the versions below the head are judged before they go
([legal holds and release](#legal-holds-and-release)).

### One run at a time

A run takes the saga's claim (`erasure_speaker/<org>/<id>`, renewed while it runs) and
checkpoints a heartbeat every 120 seconds. A run with no write deadline of its own (a
recovery pass, `loom erasure-re-verify --resume`) has 600 seconds; a run cut by its budget
checkpoints `in_progress` with the hand-off reason, and the recovery worker
(`erasure_recovery`, whose pass may run 900 seconds) resumes it. A second run while the
claim is held answers `in_progress` and writes nothing.

### Census keys and recovery

The residue census (`speaker_saga.speaker_residue`) counts per key; a document the saga
listed `held` is left out where a wait row of the erasure names it:

| Key                                                                                                                                                                  | Counts                                                                                                                                                                                                                                                                                                                                                                                                 | Reopens                  |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------ |
| `loom.discussion_turns`                                                                                                                                              | The person's turns and participants still in a head, head turns whose hash a recorded removal holds (a removed turn back under another label), and the documents past the listed ones, in a scope namespace or an included mirror, a stored version of which names the person that the saga did not record.                                                                                            | `speaker.rewrite`        |
| `loom.documents`                                                                                                                                                     | A title still due its neutral form, a deleted document found since that holds the person (a turn, a participant or a title due its neutral form), and a document recorded `deleted` with no privacy removal record.                                                                                                                                                                                    | `speaker.rewrite`        |
| `versions:<table>`                                                                                                                                                   | Rows below a rewritten head, rows of a removed deleted document, and rows of a document recorded `erased`; `versions:loom.documents` also counts a document recorded `erased` with its deleted head that holds no privacy removal record, which this step writes. A receipt and `erasure.status` label each such key by its table and "earlier versions", a deleted document not yet removed included. | `speaker.purge_versions` |
| `loom.decision_sources`                                                                                                                                              | Decisions mined after the decisions step started (on the store's clock, which stamps each edge) from a recorded document at or below the revision the saga read.                                                                                                                                                                                                                                       | `speaker.decisions`      |
| `decisions:<table>`                                                                                                                                                  | Rows the recorded decision keys still hold in `loom.memory`, `loom.memory_versions`, `loom.decision_reviews`, and their edges still served in `loom.decision_sources`.                                                                                                                                                                                                                                 | `speaker.decisions`      |
| `decisions:pg:<table>`                                                                                                                                               | Under the Postgres authority, their heads in `memory_current` and revisions in `memory_journal`.                                                                                                                                                                                                                                                                                                       | `speaker.decisions`      |
| `decision_scrub:<table>`                                                                                                                                             | What a kept decision's scrubbed versions and deleted proposals still hold: a record or field row not scrubbed or below its record's highest version, a conflict row naming one, an edge quote supporting only them, a memory version holding their text not redacted, and a proposal still stored.                                                                                                     | `speaker.decisions`      |
| `decision_people:<table>`                                                                                                                                            | The rows of a kept decision, or of a purged decision's key, whose people fields were cleared that still hold one of the person's keys: a live memory row's people tag, a record row of any version, status or writer, an owner or decision maker field row, and an owner or decision maker conflict row either side of which holds one.                                                                | `speaker.decisions`      |
| `decision_scrub:pg:<table>`                                                                                                                                          | Under the Postgres authority, the revisions in `memory_journal` of a kept decision's scrubbed memory versions that still hold their text.                                                                                                                                                                                                                                                              | `speaker.decisions`      |
| `decision_people:pg:memory_current`                                                                                                                                  | Under the Postgres authority, the live heads of a kept decision, or of a purged decision's key, whose people fields were cleared that still hold one of the person's people tags.                                                                                                                                                                                                                      | `speaker.decisions`      |
| `notes:loom.knowledge_source_rules`                                                                                                                                  | `document` exclusion rule notes the retitle would still change.                                                                                                                                                                                                                                                                                                                                        | `speaker.rewrite`        |
| `loom.read_receipts`, `loom.read_receipts_private`                                                                                                                   | Receipts that still name the person as the person read for or the audience by an identifier that is no Loom user id, in the scope's namespaces and their mirrors.                                                                                                                                                                                                                                      | `speaker.receipts`       |
| `derived:<table>`                                                                                                                                                    | Rows of the recorded derived rows: an erased memory's versions up to the one that ended its judged head that hold text, and that head while it is still live (a later write is not counted), a scrubbed memory's named versions, the rows of the head an erased document's removal named, and a scrubbed document's named revisions. Held documents are left out.                                      | `speaker.derived`        |
| `derived:pg:<table>`                                                                                                                                                 | Under the Postgres authority, the same of the memories in `memory_current` and `memory_journal`.                                                                                                                                                                                                                                                                                                       | `speaker.derived`        |
| `added:<table>`                                                                                                                                                      | What the added rows' recorded outcomes left: an erased memory's versions still holding text or its head not tombstoned, an erased document's rows, the versions below a kept head, and the person's units still in an item whose units were removed. Held documents are left out.                                                                                                                      | `speaker.added`          |
| `events:<table>`                                                                                                                                                     | The same of the ledger rows (`loom.agent_events`, `loom.agent_events_private`) and the person's rows of `loom.agent_spend_hourly`, tables no census row of their own counts.                                                                                                                                                                                                                           | `speaker.receipts`       |
| `loom.code_pr_history`, `loom.code_pr_reviews`, `loom.code_gh_items`, `loom.code_pr_decision_reads`                                                                  | Rows by the person's code-host logins in the namespaces `speaker.code_rows` strips, every version, that still hold text.                                                                                                                                                                                                                                                                               | `speaker.code_rows`      |
| `loom.entity_records`, `loom.entity_pairs`, `loom.item_links`, `loom.item_link_ends`, `loom.link_target_checks`, `loom.address_aliases`, `loom.address_alias_owners` | The person's entity rows the entities step deletes, planned again in the same reach.                                                                                                                                                                                                                                                                                                                   | `speaker.entities`       |

A census that finds residue reopens the step that owns its key and drops that step's
`pg_steps` mark, as for the Postgres-only steps.

The decision purge removes the names only a purged decision's rows held from the entity
alias map, its blocking keys and `entity_degree`, before those rows go and again after,
and fails while one is left ([decision lineage](decision-lineage.md#the-decision-purge)).
`speaker.decisions` then fails, and the `decisions:<table>` keys count the recorded keys'
rows it left. Two people erased at once whose decisions name each other lose those names
with the later purge: its prune after the deletes finds neither set of rows holding them.
Once the rows are gone, no count can tell their names from those of another row, so the
census counts the names of none.

Reads served for the person after the erasure was recorded keep adding receipts, ledger
rows and spend rollup rows: a trusted caller that still answers them, or a bot that names
them as its end user. The census counts the receipt and `events:` keys' rows stamped up
to that second only, so a person who is still served does not keep the saga from
completing ([read receipts](read-receipts.md#a-person-erasure)).

The saga keeps the newest-call row of an address a trusted caller acted for
(`loom.subject_last_seen`, an org-wide row keyed by org and subject), and no census key
counts it: the row names no namespace, so an erasure scoped to namespaces cannot tell
whether the calls it records were made in them. It holds the address and the time of the
newest call, no content ([read receipts](read-receipts.md#a-person-erasure)).

`speaker.decisions`, `speaker.derived`, `speaker.added`, `speaker.rewrite` and
`speaker.purge_versions` mark `pg_steps` once their last Postgres write has committed. A
replay after a ClickHouse restore runs every step again; after a Postgres restore, those
five less the ones the restored copy marks. A replay purges exactly the recorded decision
keys (a recompute cannot see purged rows), applies the recorded derived decisions,
judging again only a row whose stored head is no longer the one judged (a write since, or
a restore that brought back another head), applies the recorded added-row outcomes,
re-reads each recorded head and rewrites it if it holds the person again, strips the
person's code rows again, and purges below each recorded head.

### Decisions version by version

`speaker.decisions` finds a decision through the person's items (an edge of any of its
versions from one of them) and through its people fields: a stored record of the
decision, of any status or version, whose owner or decision maker holds one of the
person's keys (`decision_purge.keys_holding`, over the scope's namespaces and the mirrors
the request includes, and for an org admin's erasure every other namespace of the org
holding a decision record but mirrors and code stores, whoever confirmed). Each writer
whose records at a key hold the keys is found as a decision of its own, as each writer's
is judged and only the extractor's purged whole, so another writer's active record never
hides the extractor's decision at its key. The preview reads the same fields in each
namespace it answers, one no document of which names the person included, and lists each
decision it finds there whose row a read serves. It reads none in a mirror, whose line
counts derived rows alone, or in a namespace of the org it answers no block for, where a
decision would have no list to be in. So a decision found by its people fields in a mirror
the request includes, in another namespace of an org admin's erasure, or with no row a
read serves (deleted, in a status no read serves, or none at all), is judged there and
then and kept whatever `include_naming_decisions` asks, the person removed from it: a
confirmation deletes no decision its preview could not list, and removing the person's
keys and words is what the request asks of every decision in its reach. The receipt
counts it in `decisions_person_removed`, or on the mirror's line.
The person's keys are the entity person keys of the scope's emails, which the saga draws
from the stored email hashes once the entity key is loaded, and those of the records the
person's upstream ids name in the identity stream of each searched source of their kind,
read as a participant is linked ([person identities](entity-identity.md#person-identities))
but failing the preview on a failed read. Only the preview holds the upstream ids in
clear, so it writes their keys in its record's one `preview_person_keys` row, `[]` when
none matched, and the confirmation stores them in the scope as `person_keys`. Each found
key is recorded (`decision_found`), with the versions a page found quoting the person
(`decision_quote`), before any write.

Each recorded decision is then judged over its writer's versions and proposals, in any
state, at its key (`decision_versions_read.versions`, which answers each writer holding an active
record of a key on its own, so no writer's decision is judged or scrubbed by another
writer's versions). A version quotes the person through the sources the
erasure removes their words from; it names them when its owner or decision maker holds
one of their keys, or, not quoting, when a text or a quoted name names them. A decision
of the preview record, and one an earlier erasure left that the reach holds, is recorded
the same way, a version quoting the person when one of its texts holds a run of their
words the preview or that erasure recorded of its erased sources. A decision with no
record version is judged whole on its row's record and edges, and purged when they quote
the person (or name them, when asked).

A decision mined from a recorded document after the step began, from a revision at or
below the one the rewrite wrote (`speaker_decisions.late_edges`), read the person's words
before the rewrite removed them, and the recorded runs may not hold those words (a
document found past the preview, a turn added since). The step cannot tell which of its
versions quotes the person, so it purges such a decision whole, whatever it quotes. A
decision mined from a planned document's current text since the step ran is judged
version by version by the rewrite step, before the rewrite, as the step judges every
other.

| Judgement    | When                                                                                              | Outcome                                                                         |
| ------------ | ------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| `quoting`    | Its current version quotes the person.                                                            | Purged with every version and copy.                                             |
| `naming`     | Otherwise, a stored record holds one of the person's keys, or a version or a proposal names them. | Purged with `include_naming_decisions`; otherwise kept, and the person removed. |
| `scrub_only` | Otherwise, an earlier version or a proposal quotes them.                                          | Kept, and the person removed.                                                   |
| none         | Nothing quotes or names them.                                                                     | Untouched.                                                                      |

Naming is judged before an earlier version's quote, so a decision one run keeps is never
purged by the next: removing the person never makes a version quote or name them. Only
the extractor's decisions are purged whole (`decision_purge.purge_decisions` deletes its
rows alone). A decision another writer holds that the judgement would purge is kept: its
earlier versions that quote the person are scrubbed, its proposals that quote or
link them deleted and their keys cleared, while its current version stays as written,
since the erasure never rewrites a live head's text. Another writer's records and live row
at a purged decision's key are not the purge's either: when a stored record of the key
holds one of the person's keys, the purged decision is also recorded with the clear of
those keys alone, written as a kept decision's (items 1 and 4 below) once the purge is
confirmed: a key the purge leaves unconfirmed is cleared by the run that confirms it.

A kept decision's changes are recorded in one item (`decision_kept`: each earlier version
that quotes the person with the memory versions holding its text, each proposal
that quotes or links them, and whether a stored record holds their keys; a later
judgement adds to the item and never drops what it holds) before the step writes them,
after the purge:

1. Its records are rewritten once in place, built from storage (`records.restamp_records`
   in its erasure form, which also deletes the lower versions and field rows, which may
   hold the text or the keys): a scrubbed version's texts are emptied and its record
   marked `scrubbed`, with every conflict row naming it deleted as a redaction deletes
   them, and the person's keys leave every record's owner and decision maker refs. A
   record whose keys alone go loses only its owner and decision maker conflict rows whose
   side of that record holds one of the keys: a conflict on another field, such as an
   open one on the outcome, or an owner conflict between two other people, never held
   the keys and stays. Names, groups, bases, status and said time stay. A record
   rewritten since its read leaves the step to run again. A run rewrites only the
   records that hold one of the person's keys or of which an earlier scrub left a row
   the census counts, so a rerun leaves a settled record alone.
2. Each scrubbed version's quotes, and the speaker of an edge left supporting no other
   version, are emptied under the erasure cause, which no later extraction replaces, and
   each memory version holding its text is redacted as `memory.redact` redacts one,
   purging only the records that state its text: the records item 1 emptied, and every
   one kept as written, stay, one stamped in that version's span by an overlapping write
   included. A replay of that redaction after a restore purges the same way, keyed on the
   reason the erasure stored, which `memory.redact` refuses from a caller; it keeps no
   record that states the text. A memory version that a version left as written also
   holds stays: a scrubbed version that restates the text of the current version, whose
   memory versions hold the live head, or of another earlier version shares its memory
   versions. An edge rewritten since the stamp's read leaves the step to run again.
3. Its proposals that quote or link the person are deleted, once a read finds one still
   stored, after the quotes of the edges supporting only them are emptied under the
   erasure cause: a mined change stored as a proposal leaves its source's edge naming it.
   An edge rewritten since that stamp's read leaves the step to run again.
4. The person's people tags leave the decision's live rows: one memory version over each
   head, with the head's content (a head written since its read is read again).

No decision version is added and no said time changes, so the current version stays
current. The cached answers of each namespace holding a kept decision changed go after
these writes. `decisions_person_removed` counts each kept decision changed, once:
`speaker.decisions` counts the recorded ones, also on a rerun the census reopens, and
`speaker.purge_versions` counts them again, names their namespaces among the receipt's
reached namespaces and drops their cached answers, so one the rewrite step changed counts
too, also when a retry of that step found its item already holding the judgement and
wrote nothing. A purged decision is counted in `decisions_purged` alone. A decision
stored in a mirror the request includes, found through the copies there or through its
people fields (one found through them alone is kept, as above), is judged the same way
and counted on the mirror's line alone
(`mirror_decisions:<code>` in the saga's counts, in the line's `derived` figure, which a
platform admin alone reads), never in `decisions_purged` or `decisions_person_removed`;
behind a mirror line the request leaves, nothing is read. A decision outside the reach
is left, and one judged `quoting`, `naming` or `scrub_only` is recorded
with the runs that judged it, as is one with no record version whose row's record and
edges quote or name the person, whatever `include_naming_decisions` asks
([copies left outside](#copies-left-outside)): once the rewrite removes the person's
words from its sources, that record is how a later confirmation that reaches it finds an
earlier version still quoting them, and the preview's `decisions_outside_scope` counts
the same decisions. The census reads each kept decision's item, a purged one's clear
included (`decision_scrub:<table>`, `decision_people:<table>`, and under the Postgres
authority `decision_scrub:pg:<table>` and `decision_people:pg:memory_current`), a page of
kept decisions a statement.

A preview record without the `preview_person_keys` row was written by an earlier build,
and the upstream ids' keys can no longer be computed: the confirmation refuses it
`preview_stale`, before any rollout wait. A run whose scope has no `person_keys`, which an
earlier build stored during the rollout, fails `preview_stale` ("This erasure was
confirmed during an upgrade. Preview again and confirm.") before `speaker.decisions`
reads anything, unless a replay after a restore started it: that erasure judged its
decisions on the earlier build, and the replay takes the emails' keys alone.

## Derived rows

A document, memory or shadow row built from the person's items keeps their words after
the rewrite: a summary that quotes a meeting, a memory an agent wrote from a chat. The
preview finds them through the provenance they record, never by reading text across the
org (`server/erasure/store/derived_rows.py`), from each page of the person's listed items:

- a document whose `derived_from` link names one of the items
  (`loom.document_link_targets`), in any namespace of the org; one of the person's own
  listed items is rewritten, never erased as derived;
- a memory whose `derived_from` edge in `loom.operator_edges` (`memory.link`) points at an
  item's address, stored in the edge's namespace or in its derived shadow (a shadow row).
  The extractor's decisions are left to `speaker.decisions`;
- from the person's copies behind a block's mirror lines: a document whose
  `derived_from` link names one, and a shadow row whose label set carries one
  ([per-item rows](#per-item-rows)).

These rows are erased whoever stored them, another writer's documents, memories and
shadow rows included: the request is to remove the person's words, so a row that quotes
them is in its scope whoever wrote it. What bounds the step is the judging rule below: a
row is judged only against the person's words in the items it records as its sources,
under the labels the request erases there, so a row built from other items, or from an
item or a label the request leaves out, is kept. The person's copies behind a mirror line
are such items when the request includes their line, and left out when it leaves it.

Every edge naming a page's items is read, a page at a time in the sort key's order, so no
row is left past a cap. Under the Postgres authority a memory's head is the one Postgres
holds.

A row that records only the run that wrote it is not found. Each row found is judged
against the person's words in the items it records as its sources
(`speaker_match.basis_of`), never against their other items: it `quotes` the person
when one of its texts (a document's title and text, a memory's value with the JSON
`memory.set` stored decoded, a string as written and a structure's string leaves) holds
a run of `QUOTE_RUN` words of theirs from those sources, keyed by the org as the preview
record keeps them; it `names` them when a text names them and quotes none; else it is
kept. A row its writer deleted is judged on every version it still stores, since the
delete left them restorable.

Once every block has ended, the preview drops the person's own listed documents, their
copies behind a mirror line in reach ([per-item rows](#per-item-rows)) and the decisions
any block found, wherever a block found them, and merges a row several blocks found: it
is judged on all their sources, answered in the first of those blocks by namespace and
recorded in each, so a confirmation that leaves one of their namespaces out still judges
it. A block answers the rows that quote or name the person within the erasure's reach,
the widest the request may carry, as the confirmation reaches a row (the org for an org
admin, else the namespaces answered and the mirrors their lines offer; a row in a mirror
the request leaves is counted outside the reach at the confirmation), in namespaces the
caller administers and, for a shadow row, where the caller reads every namespace of its
label (`derived_rows`, at most 500 of each kind).
The rest within the reach are counted in `derived_more`, which sets `truncated`; those
outside it are counted in `derived_outside_scope`. Each row carries its kind, basis, path
(`derived_from` and the first item it names outside a mirror) and the start of its text,
left empty for a memory labelled `high`, a text holding a high shape
(`sensitivity.reads_high`, the rule for copied text), or a row its writer deleted: its
stored versions are judged, never shown.
Every preview answer, and every receipt of a saga that ran `speaker.derived`, carries
`derived_line`, the same words for every person (`scope_sentences.DERIVED_LINE`).

`speaker.derived` runs after `speaker.decisions`. It judges each recorded row again as
the store holds it now, a page of the record at a time, against the runs of the person's
turns in each of its sources the request erases, under the labels it erases there: those
the preview recorded and those the source holds now, so a passage removed since the
preview still counts, and an item or a label the request leaves out (a namesake's, say)
adds none. It reads those sources once for the record's page. It judges each row an
earlier erasure left that its reach holds too, against the runs that erasure recorded
with it beside those of its sources ([copies left outside](#copies-left-outside)). One of
the person's own listed documents is kept: the rewrite takes their words from it. Every
earlier version or revision of a kept row is read, a page at a time, the page's rows in
one statement, and a deleted row's no further than its first that meets the test. Every
read of the step, and the confirmation gate's read of whether a preview record holds a
derived row, is a decision statement
([decision statements](clickhouse.md#decision-statements)): a short answer would keep a
row that quotes the person, or confirm a preview while a replica without the step runs.
It records its decision on each row before any write, then applies the record:

| Decision           | Does                                                                                                                                                                                                                                                                                                                                                |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `erase`            | A row in reach whose current text quotes the person, or names them with `include_naming_decisions`, or one its writer deleted with a stored version that does. A document is removed with a privacy removal record (`purge_cause` `erasure`) and purged with every version; a memory or shadow row is tombstoned and every version's text redacted. |
| `scrub`            | A row in reach that is kept, whose earlier versions quote the person (or name them, with the option): those revisions of a document are purged in every table that holds a revision's rows (`document_purge.purge_revisions`), its head kept, and those versions of a memory redacted.                                                              |
| `keep`             | A row whose sources the request all leaves out, one of the person's own listed documents, or a row that quotes and names the person in no version judged.                                                                                                                                                                                           |
| `outside`          | A row that would be erased outside the erasure's reach, the decisions' reach: counted in `derived_outside_scope`, left, and recorded for a later preview ([copies left outside](#copies-left-outside)).                                                                                                                                             |
| `decision`, `gone` | A decision `speaker.decisions` purges, or a row of which nothing is stored.                                                                                                                                                                                                                                                                         |

An `erase` names the head it was judged on, a memory's version or a document's revision,
and the write acts on that head and what lies below it, never on a later write. A memory
is tombstoned exactly over that version while it is the live head; a deleted one, or one
with a tombstone right above it (an earlier run's, or its writer's delete, which carries
the judged text), is not tombstoned again. The version that ended the head is recorded,
and every version up to it is redacted. A document is removed only while its head is
still that revision. A row a write superseded since is judged again as stored now,
against the same sources, and the new decision is recorded before any write; one whose
third judgement in a run still asks for a write waits for the next run, as does a
document its purge left (the purge's back-pressure). The run asks for the next one only
after it has applied the rest of the record and dropped the cached answers of each
namespace where the step erased or scrubbed a row, as `speaker.decisions` drops those of
the decisions it purges.

A memory's `derived_from` edges stay: they hold the two addresses, not the person's words.
An erased memory costs one history lookup per version and one redaction per distinct text
of its key (`server/memory/app/derived_erasure.py`): a redaction also scrubs the later
versions that copy its text, whose lookup then finds them redacted and skips them. Each
redaction is a head read, two mutations that wait for every replica and the key's
derivative scrubs, run one after another, so an erasure of many derived memories can
outlast one run of the saga. A run stopped at its budget is resumed from the record,
which it applies again: a key already erased costs a head read and a read of its
versions. The census counts what a page of the record left in a few statements, however
many keys it holds: an erased memory's versions up to the one that ended its judged head
that hold text, and that head while it is still live, so a write after the erasure is
not counted; and an erased document's rows by the privacy record this erasure wrote,
else by another removal's that took the document first, an address with neither counted
while a head is stored there.
A held document is recorded `held` and left with a wait row of its own scope type
([legal holds and release](#legal-holds-and-release)). `erasure.status` answers the rows
erased and scrubbed by kind (`derived_erased`, `derived_scrubbed`) and
`derived_outside_scope`, and `erasure.list` the same three counts.

### Per-item rows

A derived row is per-item when it is stored in a mirror, or when it has items: the items
its label set carries ([labels](labels.md)) and the person's copies behind a mirror line
among its sources. Every surface of a person erasure shows such a row only to a requester
whom every item's list admits; any other reader learns nothing of it, not even a count.
`server/erasure/domain/per_item_rows.py` holds the rule:

- A row's items are its label set's items and the person's copies among its sources
  (`per_item_rows.copies`). Once every block has ended, the preview reads the label sets
  of every row the blocks found (`namespace_labels.shadow_sets`); a shadow whose copy in
  this process lacks a row's set, which another replica may have added since, is read
  again once without the copy. A row is per-item when its set carries an item set,
  whatever that set loads, or when a copy is among its sources. A set that loads fewer
  items than it counts, or none, or holds the retired marker, and a label set still not
  found carry the retired marker, which no list admits. Label sets or item sets that
  cannot be read hide the rows that need them, as a read serves no such row, and fail no
  preview. A row stored in a mirror has one item, its mirror with no address, which no
  list admits either: no preview lists a mirror's row.
- The preview takes the rows a page at a time (`speaker_derived.BATCH`): one load of a
  page's item sets (`namespace_labels.load_item_sets`) and one run of the request's
  per-item check over the distinct items of its rows with a basis
  (`namespace_labels.items_admitted`, as a read does, with the caller's token). The load
  takes the sets that fit the item rows the request has left
  (`label_scope.LABEL_ITEM_ROWS_LOADED_MAX`), charged by a set's count once it loads, the
  same bound the label scope reads of the request charge, so a preview loads at most as
  many item rows as a read. A set past it is not loaded and its row carries the retired
  marker, so it is hidden and counts on no line. A check that cannot verify admits none.
  A platform admin's role admits no item: the check alone decides.
- A per-item row the check admits follows the rules above. One it does not admit is
  recorded with the state `per_item` and is in no figure of a block: not in
  `derived_rows`, `derived_more`, `derived_outside_scope` or `truncated`. It counts on one
  mirror line, the first by code among the answered blocks' lines whose mirror holds one
  of its items, and on none when no line does. A mirror line carries that figure in
  `derived` for a platform admin only, as it carries `count`; for anyone else the line
  reads the same whether it hides no row or forty. The preview's hash covers no mirror
  line figure, which moves with writes the requester cannot see.

A row can be built from one of the person's copies behind a mirror line: a file the mirror
keeps for one of the namespace's per-item sources. The preview searches the copies only
once every live process runs migration 439 (`per_item_rows.PERSON_PER_ITEM_MIGRATION`,
read through `instances.fleet_at_cached`), since a build before it would keep such a row
whatever the request's lines say, or export it to any admin of its namespace
([rolling upgrade](#rolling-upgrade)). For each line of a block, it takes the copies there
whose turn map may name the person (S1, at most `MAX_PREVIEW_DOCUMENTS` a mirror, read one
past it: for a requester who sees the line's `count`, a mirror past it sets the answer's
`truncated`). A page at a time, it loads the live copies, keeps each whose turn map ties
the person by an email, an upstream id or a Slack id with the keyed runs of their words
there, and finds the documents whose `derived_from` link names one. A copy that names the
person by a name alone holds nothing of theirs, as the mirror's rewrite leaves it: its
words may be a namesake's, so it is neither recorded nor searched from. Once the block's
copies are read, it finds from the matching copies' addresses alone the shadow rows whose
label set carries one: the item sets that hold a copy (`label_item_sets.items_held`, which
keeps the copies each set holds), the live label sets of any shadow that carry those sets
(`label_sets.carrying`, both through `labels.sets_carrying`), and the rows any stored
version of which carries one of those label sets (`derived_rows.labelled_keys`, over
`loom.memory_versions` and the heads, so a merge changes nothing it finds, and through
both tables' `label_set_bloom` index, so the read keeps to the granules holding those
label sets), each read with sequential consistency and the query condition cache off. The
copies those rows carry are read again, a page at a time, to judge them. A row is judged
against the person's words in the copies its own label carries or its link names, never in
another copy. Nothing of a copy is answered, so a line reads the same whatever its mirror
holds. Each matching copy is recorded under its mirror's name: a `preview_doc` row in the
state `mirror`, which the confirmation's rollout gate reads, and a `preview_runs` row with
the keyed runs of the person's words there (`speaker_preview._copy_record`), which no
answer, hash or export reads, so a confirmation judges a row built from the copy against
the words the preview read. A row's path never names a copy, whose address names a file of
a per-item source: it is `derived_from` and the row's first listed item, or `derived_from`
alone for a row built only from copies. A copy is never a derived row itself, even when a
link names one of the person's listed items, whatever the search's bound: once every block
has ended, each document the blocks found stored in a mirror behind a line in reach that
the search did not match, past its bound or while it waits for the fleet, is loaded a page
at a time, and one whose turn map ties the person by an email or an id is a copy of
theirs: it is dropped from the derived rows and goes with its line
(`speaker_preview._copies_found`). One that names them by a name alone holds nothing of
theirs, as above, so it stays a derived row, judged on its text. A row's items include
every copy among its sources, whatever its current label carries, so every row found this
way is per-item.

Past the bound, a document found outside a mirror may be built from a copy the search did
not read. So for each mirror whose search was cut, the preview reads the `derived_from`
links the documents the blocks found declare into it (`derived_rows.links_into`, one read
of `loom.document_links` bounded by those documents), and a document linked to a document
of that mirror the search did not match gains the mirror with no address among its
sources. No list admits that item: the row is hidden from every requester and counted on
the line, and the export leaves it out. A row built only from copies past the bound is
not found, so the export serves it to no one.

A confirmation that includes a mirror line erases the person's copies behind it, one that
leaves it keeps them, and the preview cannot tell which lines a request will include (an
unnamed line is left; `speaker_request_from_preview` and the dashboard include every line
unless told otherwise). So the preview judges a row's basis on the copies among its
sources as on listed items, and the confirmation decides. A row built from copies, alone
or beside listed items, follows the rules above, its copies among its items: listed where
the check admits every one, else `per_item`, hidden and counted on its line; one with no
basis on any of its sources is `kept`. A row whose basis rests on copies, built only from
them or quoting the person's words in a copy and in none of its listed items, is also
recorded `from_copies` (`speaker_derived.FROM_COPIES`), so it covers no added row of its
key ([added rows](#rows-added-from-the-identifier-search)). A name of the person's holds on
a listed item whatever lines a confirmation includes. `speaker.suppress` copies, before
the first namespace's marker, the `preview_runs` rows of each mirror the request includes,
never their `preview_doc` rows, so the mirror keeps no selection and every strong match
there is still erased. `speaker.derived` then judges a row against each copy among its
sources behind an included line whose runs the preview recorded or that ties the person by
an email or an id now (`speaker_saga.Runs`), on those runs and the person's turns in the
copy as stored now, as against a listed item the request erases, and never against a copy
behind a line the request leaves or one that names the person by a name alone, as a copy
among the sources of a row an earlier build recorded may: a row whose sources are only
such copies is kept, and counted nowhere. A record a build before migration 439 wrote may
hold a row built only from copies in the state `mirrored`, recorded with no per-item
check; a confirmation judges it as any row built from copies.

Every per-item row is recorded with `per_item` and its line, and `speaker.derived`
judges it as any other: an in-reach row that meets the test is erased or scrubbed whether
or not the requester's lists admit it, since erasing shows nothing. Its decision counts on
its line alone (`mirror_derived:<code>` in the saga's counts), never in `derived_erased`,
`derived_scrubbed`, `derived_outside_scope`, the step's row count or the namespaces
reached. One left outside the reach is recorded with `per_item` = 1 and its line
(`mirror_line`), in the table and in its `outside_left` item, so the receipt's
`outside_left` does not count it, a replay writes it again with both, and a later preview
neither lists nor counts it; a later confirmation judges it, still per-item, and counts it
on that line. A preview lists and counts no row stored in a mirror there whatever its
flag, and a confirmation judges one per-item. A held per-item document counts as any held
document does, only once its hold's release erased it and never when its writer revised
it during the hold: its wait row carries `per_item:` and its line, so the receipt neither
names it in `held_derived` nor counts it in `derived_erased`, and counts its release on
its line. For a platform admin alone, each line of `erasure.status`'s `mirror_lines`
carries its `derived` figure, and a mirror the request did not name whose line counts a
row is answered as a `leave` line; `erasure.list` answers a platform admin the lines that
count a row, each with the request's choice and `derived`.

The person export serves a derived row, a decision or an added row only as a read serves
it to the requester: never a row stored in a mirror, a shadow row only when the label
scope admits its label, items included, and a row recorded with one of the person's copies
behind a mirror line among its sources only when the request's per-item check admits every
such copy. The request's `include_per_item` decides these per-item rows as any read's
(`per_item_scope`): true, or none sent, serves those the checks admit; false or `"own"`
serves none, the requester's own writes included, since the export reads no row's writer.
Those three sections then read under a `none` ceiling (`label_scope.per_item_ceiling`), so
no label carrying items is admitted and no copy is checked, and an added row the preview
recorded as a per-item derived row is left out too (`speaker_added.recorded_per_item`). A
row left out is in no figure of the export, and a page names a next one only when a later
row serves, so a page it would follow reads the same, `truncated` included. An added key
in a mirror or a shadow answers `missing`, as a key that does not exist. A document
elsewhere that is per-item only because a copy is among its sources resolves as any
document the requester reads, but a recorded row in the state `per_item` covers no added
row of its key: the key is labelled as one the preview never recorded, so the label tells
nothing of a row the check hides. Nor does a row whose basis rests on the person's copies
behind a mirror line (`from_copies`, or `mirrored` as an earlier build recorded a row built
only from them): a confirmation that leaves their lines keeps it, so `speaker.added`
erases the added row whatever lines the request includes, and after a confirmation that
includes them records it `already_removed` when `speaker.derived` erased it first. Any
other recorded row of the key covers it.

## Copies left outside

A namespace admin's confirmation reaches only its namespaces, so a decision or derived row
that quotes the person elsewhere stays, as does a decision there that names them or that
it would keep with the person removed. Each one it finds is recorded in
`loom.speaker_outside_rows` (`server/erasure/store/outside_rows.py`), one row per row and
erasure: the row's namespace, its key, its kind (`decision`, `document`, `memory` or
`shadow`), its basis, a derived row's label set, the person's hashes (their emails, chat
member ids and upstream ids as its stored scope holds them, those the preview found by the
person's stored identity included, and their names when the erasure names them by no email
or chat member id), and the keyed hashes of the person's words the row holds
(`runs_sha256`, `speaker_match.matched_hashes`). Those are the hashes, of the ones the row
was judged against, that its texts hold: runs of the person's words from the row's own
sources that the confirmation erases, as the preview recorded them and as they read at the
confirmation, and for a decision its whole quotes of the person's turns
(`speaker_match.quote_hashes`), since such a quote may hold fewer words than a run, and
the runs of the person's words it was found by (`FoundDecision.runs`), since a document
the preview did not list, or one in an included mirror, has no runs recorded. A row keeps
the few hashes its texts hold, never every run of a long source; a row rewritten after it
was left is judged on the words it held then. The table holds keys, bases, label set ids
and hashes, never text, and keeps no TTL: an unjudged row stays findable by the person's
hashes it keeps until a later confirmation judges it. A stored scope names the person by
at least one identifier, so every row keeps a hash that a later preview by the same
identifiers looks it up by, an upstream id where one of its blocks matches it. The erasure
id is part of the key, so two erasures of different people that leave the same row each
keep their own hashes. The table has no agent, user or session column, the one departure
from the identity tuple here: no principal acts on a row, as on a suppression entry, and
its namespace is the row's own. A decision's or memory's key holds its agent, user and
session, so a user erasure deletes the rows whose key names the user, as it deletes the
user's memories (`speaker_outside_rows.delete`); a session erasure keeps the memories
written in the session, and these rows with them. Each row is recorded in the saga's items
(`outside_left`), which both stores keep, before the table. A resume that records a row
again and the replay after a restore of ClickHouse write it at the version its item holds,
the one first written, below any later confirmation's mark.

A later `erasure.speaker_preview` of the same person reads the rows no confirmation judged
yet, by the person's hashes a record keeps (their emails', chat member ids' and upstream
ids', and their names' when the request names them by no email or chat member id), through
the bloom index on `person_sha256`: over the namespaces it names, or every namespace of
the org for an org-wide caller. The upstream ids are those an answered block matches
(`speaker_preview._matched_uids`): the ids a request built from the answer names, so the
preview lists the rows its confirmation judges. An upstream id hash keeps the id as the
source writes it, and a block matches a login as the histories it searches write it now,
as given where none holds it, so a row recorded under a login spelled otherwise is found
by no preview. A row left by an erasure that named the person by upstream ids alone is
found only by a preview one of whose blocks matches one of the ids: a block of a namespace
that holds a source of the id's kind or whose documents the preview reads in full, or for
a login of a repository namespace (under `["*"]`, one whose history holds the login). An
org-wide admin's preview over every namespace finds it while a namespace holds such a
source. A name finds a row only for a request that gives no email or chat member id
either, never for a request for someone else of that name that gives one. It lists in
`outside_rows`, each once with its kind, namespace, key, basis and, for a decision, memory
or shadow row, the agent, user and session its row key holds, those in namespaces the
caller administers, a row stored in a derived shadow only where the caller reads every
namespace of each label set it was left under (as the preview lists a shadow row it
finds), at most 500, read a page at a time until the list is full so a row the caller may
not list takes none of its places, and counts the rest in `outside_rows_more`. Its
`decisions_reach` says what its confirmation reaches of the rows counted outside: `org`
for an org-wide admin's, which reaches every namespace, those it cannot read included;
`scope` for another's, which reaches the namespaces it names and records the rest.

A later confirmation, in `speaker.decisions` and `speaker.derived`, reads the rows its
reach holds a page at a time, records each as judged before its step writes, and judges it
against the hashes recorded for it: one that quotes the person (a decision also when a
text of it is, whole, a recorded quote) or names them, with `include_naming_decisions`, is
purged as any decision or derived row in reach, and the rest are kept, a kept decision
with the person removed. A row the
confirmation's own preview recorded too is also judged as the preview's rows are, on the
runs of its erased sources. A row recorded on its names alone, with no hashes, is judged
on its names. It needs no grant past its own reach
and no order between the admins' confirmations: whichever confirms later judges the
earlier one's rows. Once its step's writes are done, the step writes each judged row's
next version with `removed_by` set to its erasure id and its person and run hashes
cleared, so no later preview lists it and nothing of the person outlives the erasure
there. The reads match `person_sha256` through its bloom index under `FINAL` in exact
mode, ClickHouse's default, which keeps every granule holding a newer version of a kept
row, so a mark outranks the row it judged though its hashes match nothing. A judged row
stays, marked: a resume of the erasure that left it, or its replay after a restore,
writes the row again at the version first written, which only the mark outranks. A
namespace erasure deletes its namespace's rows (`speaker_outside_rows.delete`). An
instance export refuses a namespace that holds an unjudged row: the bundle would carry
the copy, and nothing on the target finds it again
(`instance_export._refuse_owed_deletions`).

The confirmation also judges each decision of the preview record against the runs the
preview recorded for its erased sources and the hashes of its quotes of the person's
turns there (the record's `quotes`), so a source removed between the preview and the
confirmation still decides the decisions quoting it, as it decides its derived rows.

A person receipt whose steps ran on a build that records copies counts those it recorded
in `outside_left`, 0 when it recorded none, and carries `outside_line`.
`detail.outside_recorded` holds the rows each step recorded (`speaker.decisions`,
`speaker.derived`), read from its `outside_left` items once its records are in and never
below what an earlier run noted, and `outside_left` sums them, so a step a build without
the table ran adds none. A decision outside the reach found by a key alone (mined late,
read back from a change's description, or found by a later step below a purged head), or
one that quotes the person by none of the hashes it was found by once its texts are read
again, is counted in `decisions_outside_scope` and not recorded, so `outside_left` may be
below the counts outside: the CLI and the dashboard print it on a line of its own. The
line is the same words on every preview answer and such receipt
(`scope_sentences.OUTSIDE_LINE`): an org-wide admin's confirmation erases these copies;
otherwise they stay until an admin of their namespace or an org-wide admin previews the
person again and confirms; those an erasure by upstream ids alone leaves are listed only
by a preview that matches one of those ids in a namespace it searches. A receipt whose
steps ran on a build that records no copies answers neither, and the CLI and the dashboard
say an org admin's erasure deletes its copies, as no later preview lists them. On a
preview they say what its confirmation does with the rows counted outside by
`decisions_reach`: an org-wide admin's reaches them; another's leaves those outside its
namespaces and records each it would erase; an answer without the field, from a build that
records none, promises no later preview.

## Rows added from the identifier search

The preview finds the person through the sources it reads and the links rows record. A
text that names them anywhere else, such as a wiki page, an uploaded note or a memory an
agent wrote, is found only by searching for the forms they are written by. Every answer
carries `search_forms`; the [identifier search](../guides/identifier-search.md) runs
`knowledge.grep` and `memory.list` for each form over every namespace the caller lists and
appends each answer to one file. The requester adds that file with `loom erasure speaker
preview --add-rows` or the tab's Add rows found by search. Both read it the same way
(`read_added_file` in the Python SDK, `parseAddedFile` in the dashboard): a sequence of
JSON values, each `knowledge.grep` answer giving document keys (namespace, address) and
each `memory.list` answer memory ids, every other field ignored, in pages of at most 500
keys a kind (`ADDED_PAGE_KEYS`). One call takes at most 20 pages; the next call names the
answer's `preview_id` and adds its pages to the same record without previewing again,
sending the identifiers the preview was asked with, by a caller who may still preview
every namespace it searched (else 422 `preview_mismatch`). Under `["*"]` that is each
namespace the record answered, a repository whose change history alone named the person
too, admitted by name through the first call's org scope and the caller's view, so a
continuation reads no namespace list across the org. The script sends each form and
cursor to `loom call` as JSON, since a text sent as `name=TEXT` that starts with `@` is
read as a file name, and lists the namespaces with `namespace.list`, or, for a caller
that may not list the org, `namespace.list_mine`.

Each key is read again (`speaker_added.Resolver`): a document in its page's namespace, a
memory id in the one namespace holding it that the caller reads
(`id_namespace.namespaces_for_ids`). No caller reaches a mirror, a code store or a derived
shadow (`check_authorized` refuses each reserved name), so an id only those hold answers
as one none holds. A document is read as `knowledge.get` serves it to the caller
(`speaker_documents.served_heads`): a copy that every read of its namespace withholds
while its source's connection is unverified (`copy_freshness`), and a row the caller's
label scope leaves out, such as one carrying a removal the caller does not hold
(`label_scope.admits`, [labels](labels.md)), are read as missing. A memory's head is read
current from the memory authority under the caller's label scope
(`id_namespace.heads_with_admission`), the Postgres head under the Postgres memory
authority. The heads are read over every user and session of the namespace: an erasure
acts on every user's rows, and the transports refuse every `erasure.*` op to a token
bounded below the namespace (`read_scope.honours_read_scope`,
`tests/unit/test_read_scope_admission.py`), so no caller is pinned to one user. A key
the caller cannot read and one that does not exist get the same answer, `missing`, so
the call confirms no id. A memory id sent with no namespace is answered under `''`, as
it was sent, whatever namespace holds it, so a row the caller is not shown answers as an
id no namespace holds. Each line of the row's current text is matched
against the hashes of the person's forms (`keep_out.form_hashes`: an email or a mention
in any case, a login as written); a row with no matching line is `no_match`. A line's
kind is that of the person's form it holds (`keep_out.form_kinds`): `@` and a login or a
chat member id is an identifier, not a display name. A high-sensitivity memory is matched
by its key alone and listed without its value. The answer lists the record's added rows
500 at a time (`added_next` reads the next page), each one the current caller reads, with
the lines that name the person read from its current text now, each with how it writes
the person (`kind`: `identifier`, `display_name` or `name`, which a repository's kept
head shows), and the count of recorded lines no longer in it, with `gone_line`, the words
every client shows for them: how many are "no longer in its current text"
(`added_rows.LINE_GONE`), or, once every one is gone, "no line that matched is still in
its current text" (`added_rows.NO_LINE_LEFT`). The lines come from the text a read serves
the caller, numbered as `knowledge.get` numbers them: a line inside a passage the
original file hid is matched and erased with the row, but never listed, and is not
counted as gone. Rows are read 20 documents at a time, each text reduced to the lines
shown and the line hashes before the next page is read. A row whose namespace the
caller no longer reads, or never did, is left out of the list, its text unread, whoever
added it. So is a row carrying a removal the caller's label scope does not hold, by the
removals the record kept, a row deleted since included (`speaker_added._shown`), and a
row a read withholds from the caller now, a copy or a row its label scope leaves out: a
key sent now would answer `missing`, so the list names it no more than a read would. A
call reads one page of 500 recorded rows: a page the caller is shown none of lists none
and still names the next, so the list never ends early and no call reads more than a
page's heads. The cursor in `added_next` holds the last row read, sealed for its purpose
under the signing root (`secrets_at_rest.seal_handle`), so it names no row to whoever
holds it, and opens only for the preview it was issued for. The hash still covers every
recorded row. A namespace whose grant could
not be read is read as one the caller does not read: its keys answer `missing` and its
rows are left out, and the answer's `degraded` notes say rows went unchecked, the request
counted as the server's failure. A memory id sent with no namespace whose holder's grant
could not be read answers `missing` with the same note, which names no id. A call that
only lists a later page (`added_cursor` and no pages) answers `preview_sha256` `''` and
counts the rows without reading them, so a client that follows every page reads the
record once: it keeps the hash of the call that added the last pages, which covers every
row.

A labelled row is answered `missing` as well. It is stored in its target's derived shadow
and served under the target's name to a reader of every namespace it was derived from
([labels](labels.md)), so the search lists it as a row of the target, but no request names
a shadow: the resolver reads a key in the target, where the row is not, and a leave-out or
a receipt line names a row by namespace and key, which a labelled row may share with a
row of its target. The erasure reaches a labelled row through the sources it records
instead, as a derived row ([derived rows](#derived-rows)), and a namespace erasure of
its target erases its shadow with it.

The record holds no text of the rows it lists. The first call writes one
`preview_person` row: a digest of the identifiers as given, the person's keyed hashes, the
hashes of their forms with how each writes the person, and each answered namespace's part
of the hash. Each added row is a `preview_added` row in its own namespace with its kind,
label, revision, the removals its head carries and the keyed hashes of its matched lines
(`added_rows.line_sha256`, salted by the org). An added memory's row also keeps the
memory's key (agent, user, session and key), which the step erases it by, as a decision
row keeps its own: a high-sensitivity memory is matched by that key, so it may hold one of
the person's forms, until the record and the saga's items expire. The hash
`preview_sha256` gains a part, `+added`, over each row's key, label and line hashes, only
once a row is added, so a preview with none keeps the hash it had.

| Label                  | The erasure                                                                                                                                                                                                          |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `covered_by_selection` | Leaves it to the other steps: the preview lists or records it already, but not as a row the per-item check hides or one whose basis rests on the person's copies behind a mirror line, or the requester left it out. |
| `not_erased_outside`   | Leaves it: the request may not erase rows of its namespace.                                                                                                                                                          |
| `matched_item`         | The person's own item in a namespace the preview did not search: removes only their units, and keeps their later units out of later syncs.                                                                           |
| `matched_name_only`    | Leaves it: an item matched by a name alone, which a fresh preview of that namespace reaches.                                                                                                                         |
| `head_kept`            | A repository's document, whose repository writes it again: keeps its current text, purges every version below it, and names the follow-up beside it.                                                                 |
| `head_clear`           | The receipt's, never a preview's: a `head_kept` document whose current text no longer holds the person's identifiers or names at the step: purges every version below it.                                            |
| `erased_whole`         | Erases it with every version, every author's text; a synced document is also kept out of later syncs while a version of it holds the person's identifiers or names.                                                  |

A request may erase added rows in the namespaces the preview searched and, for an org-wide
admin, in every namespace it administers, a restricted one only with its grant
(`speaker_added.may_erase_outside`). The person's words are where the search found them,
not only where the preview looked, and an org-wide admin may already erase each of those
namespaces whole, so the write is no wider than the admin's own reach; a namespace admin's
confirmation never writes past its namespace. The label is the previewer's, so `prepare`
asks the rule again of the confirming caller for each namespace the preview did not
search that holds a kept row (`speaker_added.check_reach`) and refuses 403 without naming
it: a preview saved by an org admin and confirmed by a namespace admin, or by an admin
whose role was withdrawn since, erases nothing. A grant that could not be read is told
apart from a refusal: the preview labels the row `not_erased_outside` and its `degraded`
notes say a grant went unread, and `prepare` refuses 503 `BACKEND_UNAVAILABLE`
`grants_unread`, retryable. A row in a namespace the preview did not search shows
`not_searched_line`: the person's other items there are not erased. The
receipt names those namespaces in `scope.added_namespaces` under
`ADDED_NAMESPACES_LABEL`, each one as the reader's view shows it, as the namespaces
reached past the scope are. Every view's `scope_sentence` ends with the same two sentences
(`scope_sentences.SCOPE_TAIL`): rows the search finds join only when the requester adds
them from the search's file, and an added row in a namespace the preview did not search
takes only itself and the derived records quoting the person there.

The request leaves a row with `added_left_out` (NS/ADDRESS or NS/memory_id); every other
recorded row is changed as its label says. A leave-out only narrows, so it is not
hashed; one that names no recorded row is refused 422 `preview_mismatch`. A leave-out of
a row whose label changes nothing (any outside `added_rows.ERASING`) is accepted and
changes nothing: a `covered_by_selection` document goes or stays with the selection. So
the CLI's `--skip-document` also leaves an added document out of the selection when its
namespace is one the preview searches, as a selection naming another is refused 422: one
the preview names, or under `["*"]` one the saved answer answered. An `["*"]` preview
whose answer covers a document a token leaves out runs again with it left out of the
selection. Each listed row says whether the erasure changes it (`erases`), and the
dashboard shows a leave-out only on such a row; its confirm step counts the leave-outs of
the listed rows that change. `prepare` reads each kept `erased_whole` or `matched_item`
row's current text again and refuses 409
`preview_stale`, naming it in `added_rows`, when a line the preview showed is no longer
in it; a row deleted since is not stale. A kept row the list leaves out for the
confirming caller, such as one another admin added through `preview_id` that carries a
removal this caller does not hold, refuses `preview_stale` without being named, changed
or not: a confirmation erases no row its caller cannot see, and that caller could not
leave the row out, since `added_left_out` names a row by a key it is never given. The
caller previews again, and its own preview records only rows it reads. When a grant that
decides whether the caller is shown a kept row could not be read, `prepare` refuses 503
`BACKEND_UNAVAILABLE` `grants_unread`, retryable, rather than `preview_stale`. A
namespace the preview did not search where a kept row needs an entry (the person's item,
or a synced document erased whole) counts toward `erasure_keep_out_max_entries`, and at
the limit `prepare` refuses 409 `suppressions_full` naming it; an erased memory or
upload needs no entry.

`prepare` keeps the hash of the rows the erasure changes in the stored scope
(`added_sha256`). `speaker.suppress` copies the record's person row and added rows under
the erasure's id with the rest of the record, once: the person row is copied last, and a
resume or a replay that finds it copies nothing again. A call with `preview_id` may add
rows to the record after the confirmation, so the first copy stops the saga with
`preview_stale` before anything is erased, copying no person row, when the rows the
erasure changes no longer hash as `prepare` checked them. Its entry in a namespace the
preview searched gains the addresses of the synced documents erased whole and the
person's form hashes; an entry in a namespace it did not search is limited to the added
addresses and the person's items there, so it keeps nothing else out
([suppression](#suppression)). The step and the census wait for the sync turns of each
namespace that gets a limited entry as for the scope's own, since a turn running there
read the entries before the limited one existed; the step keeps those namespaces in the
run's detail, where the census reads them.

`speaker.added` (after `speaker.derived`) records each kept row's outcome as an `added`
item before its write, then acts on a memory by the id the preview read: its head is
tombstoned as the memory authority holds it while the head at its key carries that id,
and every version of that id redacted, the versions read inside `ch.decision_reads()`. A
key deleted and written again since holds another memory under a new id, which no
preview showed, and the step leaves it; a memory whose id has no live head and no
version left to redact is recorded again `already_removed`. An upload or a synced
document erased whole is removed through the privacy removal funnel, naming the source
its head names, and purged with every version; the person's item has their units removed
by the rewrite; a repository's document is purged below its head, and recorded
`head_clear` with outcome `erased` once its head no longer names the person. A document
a hold covers, live or deleted since the preview, is recorded `held` with the outcome
its release applies (`released`) and waits: the person's item through the rewrite's own
wait row, a repository's document through a wait row of scope type
`speaker_added_below`, whose release runner purges below its head, and any other one
through a wait row of scope type `speaker_added`, whose release runner erases it with
every version. The wait row's scope type carries what its release does: a hold may
outlast the saga's items, which expire 90 days after the request. A row the saga
recorded keeps its outcome on a resume or a replay and only has its writes done again,
each one idempotent, unless a hold covers it now: a hold placed after its outcome was
recorded and before the writes finished turns it `held`, with that outcome as
`released`, and its wait row is written, since a removal defers a held document and a
purge below a head reads no hold. A document recorded `held` that no hold covers any
longer and that is still there is judged again, since its hold was released before its
wait row could run. The receipt lists each row the reader can read, in a namespace it
reads and carrying no removal its label scope does not hold (by the removals the preview
recorded), the first 500 in (namespace, key) order with no cursor (`added_rows_total`
counts every kept row, and the CLI and the dashboard print how many are not listed),
each with its outcome (`erased`, `units_removed`, `head_kept`, `held`,
`already_removed`; a held one, once its release ran, the outcome that release applied)
and the outcome's fixed words (`added_rows.outcome_words`; a `head_clear` row's are its
label's, since its current text stays), which the dashboard and the CLI print as they
are, the source that holds a synced document upstream and `FOLLOW_UP_LINE` beside a
repository's kept head, and counts the rows erased by kind in `added_erased`, a released
one only when its release erased it. The receipt has no separate list of the copies held
upstream: each erased synced row names its source on its own line, where the reader
reads the row. A row in a namespace whose grant could not be read is left out of the
list and still counted, and the answer's `degraded` notes say so, which the CLI prints
and the dashboard shows under the receipt. `added:<table>` census keys count what the
recorded outcomes left: the versions below a kept or clear head, never its head, no held
document, and the versions holding text and the live head of each memory erased or found
already removed, read by its key and its id in one statement for every memory
(`derived_rows.memory_left_by_ids`), so another memory written at its key since is not
read.

Preview again of a completed erasure, within 89 days of its request, sends
`from_erasure` with the erasure's namespaces: the preview of the namespaces sent carries
its added rows and their leave-outs, as `--from-preview` carries them from a saved
preview, and not the documents it left out of its own selection. The caller must
administer every namespace of the erasure's scope; otherwise, or past 89 days, 422
`erasure_not_found`. A call carries as many pages of the erasure's rows
(`ADDED_PAGE_KEYS` keys of a kind a page) as its own `added_rows` leave of 20, so it
resolves no more rows than a call that adds its own; while rows are left, the answer's
`carried_next` names the call that carries the next ones into the same record, with
`preview_id` and a `carried_cursor` sealed as the listing's is. The erasure is checked
again on every call, and each answers the leave-outs of every row carried so far that
its listing shows the caller, so the last call's hash and `added_left_out` cover them
all; the dashboard follows `carried_next` before it shows the answer. A carried row is
answered as the listing would show it: one in a namespace the caller does not read, or
gone since, is neither recorded nor named in `added_unrecorded`, which lists only keys
the call's own `added_rows` sent, each under the namespace its page named, a memory id
sent with no namespace under `''`. The dashboard's **Preview again** of an open preview
lists the record again from its first page and carries every row listed, so a row an
earlier listing left out behind a grant it could not read is carried once the grant
reads, and the listing's note joins the new answer while it does not. Its leave-outs
stay only for the rows carried into the new record and added again; a preview of other
namespaces starts a record with none, so a request never names a row its record lacks.
`--from-preview` carries the rows its saved file lists, since the record may be gone by
then, and repeats the file's note that a grant left rows out.

## Suppression

These writes apply a namespace's active entries (`server/knowledge/app/suppression.py`),
a discussion write with the saga's renderer and match, so a re-sync stores the saga's
text. The direct write ops (`knowledge.upsert`, `knowledge.add`, `knowledge.bulk_add`,
`knowledge.update_metadata`) apply none.

| Write path                                                | Applies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A sync turn (`discussion_writes.write_item`)              | The suppressor its gate read (`source_gate.open_gate`), or one read once for a turn the gate does not serve (`discussion_writes.turn_reads`). An unreadable entry list blocks a gated turn (`suppression_unreadable`); in an ungated turn the failed read is kept for the turn and each write fails, its item waiting. Either way it writes nothing that could bring words back.                                                                                                                                                                                                                                                                                     |
| An archive import (`_ArchiveSide`)                        | The sync turn's suppressor, through `write_item`. Its preview reads the text that write would store (`discussion_writes.as_stored`) and counts the messages kept out as `excluded: person`. Under an entry, a member name the turn cannot read pauses the leg (`participants_unreadable`).                                                                                                                                                                                                                                                                                                                                                                           |
| A recording summary (`recording_summaries.write_summary`) | The turn's suppressor, on the meeting's map before the suppression, or on a stored meeting's map with the participants the store gives now and, while an entry is active, the turns it reads as the placeholder: a meeting whose speakers, participants or topic an entry names has no summary written, since a summary retells their turns, and its stored summary is retired as the erasure decided. The end of a turn that reads every copy, and of another turn at most once an hour, also retires a stored summary built from an earlier revision of a transcript whose rewritten map an entry names or holds the placeholder of (`recording_summaries.sweep`). |
| A transcript upload (`ingest_run`)                        | At conversion, then compares the entry ids again under the source claim before the row: an erasure registered meanwhile retries the job.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| A retried upload's turn map (`_map_published`)            | The map of whichever conversion reproduces the stored text.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| The turn backfill (`turn_backfill`)                       | Under the turn lease: a map an entry changes is kept only when the stored text is the same without the person; else it reads `section`. The entry ids are compared again before the maps are written.                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `knowledge.move` into a namespace (`move._claimed`)       | The target's entries: a document whose text or title they change is refused (`suppressed`, with `suppression_entry`); an unchanged one moves with the suppressed map. The content test runs on a document of any kind, refused the same way.                                                                                                                                                                                                                                                                                                                                                                                                                         |
| A sync write (`source_sync.write_document`)               | The content test ([upstream ids, forms and change history](#upstream-ids-forms-and-change-history)) with the turn's suppressor: a version an entry holds is not written and the stored copy is retired.                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| A source worker's put (`knowledge.source.worker.put`)     | The content test: a version an entry holds is answered `unchanged` and not written, and the source's copy is retired.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| Any upload (`ingest_run._refuse_kept_out`)                | The content test, before the text is chunked: a version an entry holds fails the job `suppressed`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Change history (`pr_history`, backfills)                  | The code namespace's entries, by author login: a held author's change, review comment or issue is written with its text empty, and its description is not queued for read-back.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

A write that carries the head's map for the head's own text
(`discussion_writes.carried_maps`) applies none: the text is already stored. An entry
hits a write by a speaker key's hash (an email, a chat member id, a name, an upstream id)
or a title's word-run hash; a write no entry names costs one hash per key. A `limited`
entry applies only at the documents it names (`added_sha256`, `unit_sha256`). Each entry
that drops turns writes one `speaker.suppressed` audit row in the namespace where the
document is stored, its subject the entry, the erasure, the document's address hash, the
turns and comments kept out (and, for a change-history row, its `kind`), the source id
and the reason `excluded: person`, never the person; a mirrored source's lands in its
mirror. A decision mined from a held document whose current version quotes the person,
at its head by the entry's match there or in a version below it that a decision cites,
judged there as the release judges them (or that names them, when the erasure asked), is
purged as soon as it is mined (`speaker_saga.after_mined`): memory is not held. Its key
is written on the document's wait row first. A key that purge leaves unconfirmed fails the
mining try: each later try purges the keys the row names with those it finds, and so does
the release. A mining also stores the person's words in a version that is not current,
or in a proposal, when it places a change onto another document's decision: a change said
before the decision's current version is an earlier version, and one to a decision a
person stands behind is a proposal. A decision only such a version or proposal of which
quotes the person is judged over every version and proposal at once and kept as
`speaker.decisions` keeps one (items 1 to 3 of
[decisions version by version](#decisions-version-by-version)): those versions are
scrubbed and those proposals deleted (`speaker_saga._keep_quoting`). A change that a write
since its read leaves fails the mining try, and the next try finds the decision again.

A namespace keeps at most `erasure_keep_out_max_entries` active entries, a live setting
from 1,000 to 50,000. A read of the whole list asks for one row more than the setting;
more rows, or one that does not decode, read as unreadable and the write fails closed.
These writes read the whole list, so a value below a namespace's entries stops them there
until entries are removed or the value is raised:

- every source sync write, of any kind (a gated turn at its gate, which blocks the turn);
- the GitHub change-history pass, its merged-change walk and its backfill commands;
- a transcript upload, a meeting or chat moved into the namespace, and the turn backfill.

Those writes run their content test on the list they read. The content test of a source
worker's put, and of a move or an upload of a document that is no meeting or chat, reads
only the entries that erased the document at its address whole
(`speaker_entries.erased_whole_at`), so those writes go on past the bound. That read finds
those entries' ids from the narrow columns first and then reads every column of those
entries, so each other entry of the namespace costs only its id, state and
`added_sha256`. The direct write ops apply no keep-out.

A sync turn reads the list once, the writes it runs at once (a worker copy turn's visits)
waiting for that read, and drops it when the turn ends (`discussion_writes.turn_reads`),
so a pass holds one list per turn in flight: up to `knowledge_source_sync_concurrency`
namespace source turns at once (4 by default) and the mirrored sources' worker copy turns
(`knowledge_source_worker_turn_concurrency`). Measured against a local ClickHouse with
`PYTHONPATH=$PWD .venv/bin/python bench/keep_out_memory.py --entries <n>`, one process a
size, with entries of about 40 hashes each (the address read is for an address no entry
erased):

| Active entries | Read    | ClickHouse peak | Held by the process while the turn runs | One address read |
| -------------- | ------- | --------------- | --------------------------------------- | ---------------- |
| 10,000         | 30 MiB  | 80 MiB          | about 125 MiB                           | 1.6 MiB          |
| 50,000         | 151 MiB | 417 MiB         | about 620 MiB                           | 8.2 MiB          |

Entries stay until an admin removes one ([words kept out](#words-kept-out)), or a
namespace erasure or the org's deletion removes them (`speaker_suppressions.delete`); no
TTL, since a re-sync would bring the person back.

## Upstream ids, forms and change history

An entry may hold, besides the speaker request's identifiers, the person's upstream ids
(`uid_sha256`: `person_hash(org, 'uid', '<kind>:<id>')`, the source kind lower-cased and
the id as stored), the address hashes of the synced documents the erasure deleted whole
(`added_sha256`), the hashes of the forms a text writes the person by (`form_sha256`),
and the address hashes of the person's documents in a namespace the erasure did not
search (`unit_sha256`, with `limited`). A speaker erasure writes `uid_sha256`, the hash of
every upstream id its request names, once every live replica runs migration 296; the
other columns are read and not written. An entry without upstream ids or forms matches on
the speaker request's emails, chat member ids and names alone.

- **Upstream ids.** A turn map's builder sets `Participant.store_kind` for a store id
  that is an upstream author id (the Slack render sets `slack`), and the map keys the
  participant as `uid:<kind>:<id>` when the kind is one of `discussion.UID_KINDS`, the
  kinds whose builders set it (`Participant.upstream_id`). An entry matches the key's
  hash, and the participant's turns are removed as for an email match (basis `uid`,
  between `email` and `slack_id`). The kind is stored with the participant in
  `loom.discussion_turns`. A `github` source's issue maps set `github` with GitHub's
  numeric user id as `id:<n>` for the issue's author and each commenter
  (`uid:github:id:<n>`). The change history below keys the same kind by login
  (`github:<login>`), and no login holds a `:`, so a login made of digits never matches
  another person's numeric id. A `linear` source of teams sets `linear` with the
  tracker's user id for an issue's author and each commenter (`uid:linear:<id>`). A
  `notion` source's page maps set `notion` with the store's user id for the page's
  creator and each block's creator and last editor (`uid:notion:<id>`): each turn is a
  run of one creator's blocks, so an entry on a creator's key drops their blocks whole
  and keeps everyone else's, and a last editor of another's block is marked
  `edits_unattributed`. The preview matches these keys by the user id given as an
  upstream id (`KindSpec.author_id_form`: `github:id:<number>`, `linear:<user id>`,
  `notion:<user id>`); no email finds them, so a source of these kinds answers
  `no_author_ids` while the request gives no id of its kind, and a `linear` source whose
  items read projects or data sets other than issues, which name their authors by display
  name alone (`KindSpec.authors_keyed`), answers it whatever ids are given. The person's
  login given as a name finds their GitHub issues and comments by their turns' labels when
  it holds at least three letters (`person_hash.MIN_NAME_CHARS`, the least a name may
  hold); a shorter login finds none. A Notion block's turn names no speaker, so no name
  finds it, and a `notion` source answers `no_author_ids` under names alone too
  (`KindSpec.names_authors`). Every write of a `github`, `linear` or `notion` document goes
  through `native_write.write_native`, which runs the speaker suppression first, so a
  commenter or a block's creator an entry matches is left out of every later write and an
  author it matches leaves no `source_author` or `author:` tag. A page whose copy has no
  map at its revision (stored before its kind's maps, or its map's write failed) is read
  again at its next listing (`source_sync_notion.refetch_unchanged`), through the same
  write.
- **Turn-mapped pages.** A page of a page store is a discussion only when it holds a
  meeting block (`discussion_kind`, `meeting`), so only such a page's hits name speakers.
  The speaker reads take every page with a map (`discussion.turn_mapped_doc`, and
  `TURN_MAPPED_DOC_SQL` in S1, S1d and their counts), and the saga's mined-decision
  check reads the same test, so a key the request matches finds each page whose map names
  it, and the page's passages by their authors. A page that is no discussion is read only
  by its stored map, never by `<label>: ` paragraphs of its text, and one with none is not
  read. S0, S2, S3m and the title statements keep to discussions: a page with no map is
  not a discussion awaiting one.
- **The content test** (`server/erasure/domain/keep_out.py`). A form is an email, a login
  and its `@` mention, a chat member id's mention, raw mention and display names, a
  numeric account id's raw mention (an upstream id holding a `:`, as `github:id:<n>`,
  gives none), or a name of up to five words; each is stored as
  `person_hash(org, 'form', f)` (a name as its word-run hash), never in clear. A write
  asks which entries erased the document at its address whole: a sync write
  (`write_document`) asks the suppressor its turn applies, a transcript upload and a
  meeting or chat moved into a namespace ask the suppressor they read for its turns, and a
  write that applies none (a source worker's put, a move or an upload of another document)
  reads only those entries, by `has(added_sha256, <address hash>)`. Only when one did does
  it hash the form-shaped tokens and word runs of the version's title and text, one at a
  time and once for every such entry, until one is a form an entry holds. That hashing
  runs in a worker thread, since it takes about 1.7 s a megabyte of text. A held version
  is not written. A sync write retires the stored copy as an upstream deletion retires
  one (cause `store_retired`, mechanism `erasure`); a put answers `unchanged`, a status
  every worker already handles, and retires the source's copy (reason `kept_out`). Under
  a legal hold either writes a `store_retired` deferral instead, which the release leg
  runs and a later listing does not cancel. A move is refused `suppressed` naming the
  entry, and an upload fails `suppressed`. A version that writes none is stored. An
  address no entry erased is never read. A page a source quotes after the item's text
  ([quoted pages](document-sources.md#quoted-pages)) is tested alone, as fetched, once
  the item's own title and text passed: a page that writes a form is not quoted, and the
  version is stored without it, so a linked page never keeps an item out or retires its
  copy.
- **Change history** (`server/code/app/pr_keep_out.py`). A GitHub entry's change history
  names each author by login. The change-history pass reads the code namespace's entries
  at most once per entry, inside the entry lease, and the merged-change walk at most once
  per step; the `backfill-prs`, `backfill-reviews` and `backfill-items` commands read them
  at most once per run. Each reads them on its first rows to write, so a pass or a step
  with nothing to write reads none. The pass writes its audit rows as
  `worker:code-pr-history`, a command as the operator who ran it (`cli:<user>`). A change,
  review comment or issue whose author's `uid:github:<login>` an entry holds is written
  with its text columns empty (title, description excerpt and lexemes; a comment's body;
  an issue's title), its number, author and times kept, so the history keeps its shape and
  no read serves the person's words. Its description is not queued for read-back. Each
  write that kept rows out is followed by one `speaker.suppressed` row per entry, change
  and `kind` of row: `item` for the change's or issue's own text (its history row and its
  item row hold the same text) and `review_comment` for its review comments. Its address
  is the change's or issue's web address (`remote.pr_web_url`, `remote.issue_web_url`), or
  the repository id and the number for an entry whose web address is not known, and its
  source id the repository's id. An unreadable entry list writes nothing.

## Words kept out

An entry (`loom.speaker_suppressions`, one per erasure and namespace, id `sx_<12 hex>`)
holds the erasure id, the reference, the person's identifiers as `person_hash` values,
the narrowed and retitled documents' hashes, the decision reach, the identifier counts,
the upstream ids, documents and forms of
[the keep-out](#upstream-ids-forms-and-change-history) and its state, `active` or
`removed`. It holds no identifier in clear and no requester: it has no TTL, and the
ledger row that names the requester leaves at 90 days.

`erasure.suppressions_list` (`server/erasure/app/suppressions.py`) pages a namespace's
active entries newest first, by `(created_at, entry_id)`, under a cursor bound to the
namespace and to the hash of `person_email`, so a cursor pages no other list. Find by
email filters on `has(email_sha256, person_hash(org, 'email', email))`; the email is
neither stored nor logged. Per page it reads:

| Read                                  | From                                                    | What                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ------------------------------------- | ------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `speaker_suppressions.page`           | the entries, `FINAL`, `state = 'active'`                | the page, one row more than the limit                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `speaker_suppressions.dropped_counts` | `loom.audit_log`, prefix `(org, namespace, event_type)` | per entry, the turns of its `speaker.suppressed` rows and the documents they were in, each document once at its largest drop (a Slack thread written again writes a row each time); the change-history comments, each change's `kind` of row once at its largest drop, in no document; and the last drop                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `ledger.speaker_requesters`           | `loom.erasure_requests` by `id`, live rows only         | each erasure's requester, its scope namespaces, none for a scope the parser refuses (`scopes.SPEAKER_SCOPE_NAMESPACES`), and those its `namespaces` key holds (`scopes.SPEAKER_SCOPE_HELD`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `document_state.stored_at`            | `loom.documents`, prefix `(org, namespace)`             | for the page's `added_sha256` hashes, which a live head stores: the addresses whose sha256 is among them, a statement that hashes every row of the namespace (about 0.6 s for 1.9 million rows), then their heads under the caller's label condition (`documents.admitted_heads`). An entry counts each of its hashes no live head stores as a document kept out whole (`documents_held_out`); a purged document leaves no row, and a head the condition hides from the caller counts as kept out, as Check a link answers its address as holding nothing. The namespace's mirror is not read, so a mirror copy counts while the entry holds it, and under the Postgres authority a document stored again counts until its commit is published. The count runs beside the page's other reads, under one deadline over all its statements, `erasure_held_out_read_s` (5 s by default, at most the read timeout), each stopped when it is cut; past it, or on a failed read, the page answers with `documents_held_out` null and `held_out_unread` in `degraded` |

There is no counter table: the audit rows are the record, and an entry's rows sit under
one prefix. A mirrored source's drops are filed under its mirror, so they count for no
entry, as no other figure counts a mirror. The requester is served only where
`speaker_authz.saga_view` admits the caller to that erasure, its rule applied to the
page's scopes at once (`visible_scopes`: one view read, at most one `row_in_scope` per
namespace): every namespace admin reads an entry's erasure id and reference, but the
requester belongs to the saga's record, which `erasure.status` serves by that rule. The
requester of an erasure whose stored scope the parser refuses goes to an org-wide admin
alone, as status serves the erasure: through a view that reaches every namespace the
scope holds, or, when those cannot be read, a view that hides nothing. While the view
cannot be told or a failed read cut it, the page lists every entry with no requester,
and a cut view's page counts as the server's failure. A `limited` entry answers
`limited_to_added_rows` and `limited_line`, which says it keeps the person out only of
the documents added from the namespace; no answer names an address or a hash.

`erasure.suppressions_remove` takes `confirm` equal to the entry id (`CONFIRM_REQUIRED`
otherwise) and writes the entry's next version with every column copied, `state`
`removed`, `removed_by` and `removed_at`; an entry already removed answers
`removed: false`. Each Remove of an entry, the one-document Remove below included, reads
and writes it under a deployment-wide claim on the entry, so no two build their versions
from the same row, and stamps a version past the row it read, which replaces that row
even when this server's clock is behind the one that wrote it; another Remove holding the
claim past a 5 s wait answers 503 `OVERLOADED` (`retry_after_s` 1) and writes nothing.
Every suppressor read takes `state = 'active'`, so the next discussion write whose gate
opens stores the person's turns. A document already rewritten stays rewritten: Loom keeps
no copy of the turns it removed, and only the source can send them again. The release of
a legal hold reads an entry in any state (`speaker_suppressions.entry`), so a document
that waits for the erasure is still erased on release. A removed entry no longer counts
toward `erasure_keep_out_max_entries`. The op is audited with the entry id, and is hidden
from MCP: a namespace admin removes an entry on the dashboard or the CLI.

With `address`, the op lets one document the entry keeps out whole back in instead. The
confirmation is the address: a build that does not know `address` ignores it and refuses
a `confirm` other than the entry id (`CONFIRM_REQUIRED`), so a request confirmed with the
address removes nothing there, where the entry id would remove the whole entry. The
handler refuses, each with 422 and in this order:

1. `confirm` equal to the entry id (`confirm_is_entry_id`), and one other than the address
   (`confirm_required`), before any read;
2. after the entry's read (unknown: 404; removed: `removed: false`), a link that resolves
   to no address (`link_not_recognised`, in Check a link's words). The link is resolved
   as `knowledge.source.locate` answers it to the caller (`source_locate.resolve_entry`),
   from its link forms, its sources' approved link patterns and stored links, never from
   a stored head, since a document kept out whole has none; a match answered by its
   listing state alone carries no address.
   The resolution reads what that op reads, the keep-out entries holding the link's
   addresses included, so a read that fails, or more holders than
   `erasure_keep_out_max_entries`, answers 503 `BACKEND_UNAVAILABLE` instead and removes
   nothing;
3. a link that resolves to more than one address, held or not (`link_ambiguous`, naming
   each in `addresses`): a page with two copies is let back by the address of one. The
   message quotes the addresses, or counts them when they cannot be listed together, so
   the failed call's ledger row, which drops quoted text, holds none of them;
4. an address the entry does not hold in `added_sha256` or `unit_sha256`
   (`address_not_kept_out`). The hash is taken at the address a write tests
   (`source_locate.tested_at`), as Check a link reads the holders: a mirrored worker
   copy's address without its suffix;
5. an address the entry holds only in `unit_sha256` (`address_keeps_units`): removing it
   would let the person's words back.

Refusals 4 and 5 are decided from the entry read again under the entry's claim, so a
write that landed during the link's reads is carried rather than overwritten, and an
entry removed meanwhile answers `removed: false`.
`speaker_suppressions.remove_address` writes the entry's next version from that row,
every column carried but `added_sha256`, which loses the one hash, through
`governed_write` against that row: one widening record names the hash. An address the
entry holds in both `added_sha256` and `unit_sha256` is let back whole and its units
stay out. A `limited` entry left with no address and no unit ends in the same version,
`removed` as above. The document is stored at its next sync, as its source then has it,
unless another entry holds it. The audit subject is the entry id and the sha256 the
entry held the address by, never the address or the link. The dashboard (**Let a
document back in…** on the entry, or beside a whole holder in Check a link) and
`loom erasure suppressions remove --address` show what letting it back does and the
other entries that hold the address, from one `knowledge.source.locate` call, before the
address is typed. Neither sends the entry id as the address or the confirmation, and
each maps the older build's `CONFIRM_REQUIRED` to "This server cannot remove one
document yet; nothing was removed." and never resends.

## Legal holds and release

A hold wins over a speaker erasure. The saga lists a held document and leaves it, and a
write that an entry hits on a held document stores the person's turns: both write a wait
row (`erasure_hold_waits`, with the entry id and the turns kept) with `reopen_done`, so
turns stored again under a later hold are erased at its release too.
`speaker.purge_versions`, the census and the retitling of rule notes read a document as
held where the saga listed it and a wait row of the erasure names it, `waiting` or
`done` (`speaker_saga._held`). A listed document no wait row names is read as any other:
the purge reads the holds before it purges there, the census counts what it holds of the
person, and the retitling of rule notes reads the title of its head. A held write where
the person only attends, or only a title names them, writes its wait row too, with no
turn counted. A sync write reads the holds of where its document lives, a mirrored
source's in its mirror: from its gate, or once per turn for a turn the gate does not
serve. Holds that cannot be read fail a write an entry hits, so nothing is stored
without turns a hold may keep. A held copy in an included mirror, which holds no entry,
waits on the entry of the namespace it mirrors, and that entry's decision reach names the
included mirrors as the saga's does. On release the runner
(`hold_waits.RELEASE_RUNNERS["speaker"]`, `speaker_saga.erase_released`) reads the
entry, a mirror's from the namespace it mirrors (`mirrors.home_of`), and, for each
document no other hold keeps, judges its head as the saga would. In an included mirror
that is as `plan_document` judges a mirror's document: the choices made for the namespace
it mirrors, which its entry holds by address, leave a copy at the same address alone, and
a head that names the person by a name alone holds nothing of them. In a scope namespace
it applies the entry's narrowing and title choices, and a match by a name alone counts,
since the entry does not record which documents the preview listed, except in a document
the saga recorded `erased`: a head there that names the person by a name alone stays,
live or deleted, as the saga left it. It purges each decision whose current version
quotes the person (or that names them, when the erasure asked), at the head and in the
stored map of each revision below it that a served decision edge cites, where a turn is
the person's under a label the entry keeps in a document it narrows, and otherwise only
when tied to their email, upstream id or Slack id (in an included mirror by those ties
alone): the entry does not record the labels the preview showed. The release judges a
decision on that one document and changes no decision it keeps: one only an earlier
version or a proposal quotes stays there as it is, since `speaker.decisions` changed one
stored before the entry and the mining that stored it one stored since
([suppression](#suppression)). The rewrite step judges a decision
mined from a document's current text since `speaker.decisions` ran as that step does,
purging or keeping and changing it. It then rewrites a live head that holds them and
purges the versions below every live head. A deleted head that holds the person, by a
turn, a participant or a title to neutralize, or the deleted document an `erased` record
names, is removed for good with every version. Below any other deleted head every row is
purged and the head stays, as below a live one: a document written at the address during
the hold is not the one held. A live head the release is rewriting that is deleted or
purged after it loaded the page waits for the next try, which judges what is there, and
one written over after the load is judged at once by the rewrite's second try, which
first reads the holds again: a head a hold covers waits for the next try. A deleted
head written after the load waits for the next try only where the release was removing
the deleted head it loaded (`remove_deleted` answers the address `moved`). Where it
purges below a deleted head that stays, at the revision it loaded, or below a loaded
live head, rewritten or not, at whatever head is there then, the address finishes
without judging a head written since; the keep-out entry covers that later write. Every
row of a document recorded `erased` with no head left is purged, once the decisions mined
from any of its versions that quote the person, judged by the entry as below a head, are
purged. The keys of the
decisions it finds are written on the wait row (`decision_keys`) before the purge, which
deletes their heads first: a key the purge leaves unconfirmed is found by no later read,
so each pass purges the keys its row names as well as those it finds, and the document
keeps its text and waits until every one is confirmed. A
document that conflicts twice, whose removal a hold defers, or that still holds the
person stays waiting. Under the Postgres authority a document whose head is at a version
ClickHouse does not hold waits for the next try with its decisions and every row of its
address, as `speaker.rewrite` fails for one ([steps](#steps)), until a reconcile
publishes or deletes that head.
When the entry is gone (a namespace erasure removed it with the
namespace's documents), the runner rewrites nothing and still purges the keys its rows
name, which may lie in other namespaces of the entry's reach.

The purges of the saga and of the release runner delete an original or extraction
artifact only where no stored version of a document under an active hold names it
([older versions and originals](legal-holds.md#older-versions-and-originals)). The
runner's purge of a released document deletes the originals its versions name, unless
something still needs them (a live document, an open upload or an open job) or a document
another active hold keeps names them.

A derived document under a hold waits on a row of its own scope type, its revisions in
`decision_keys` (`revision:<n>`): `speaker_derived` with the revision judged when the
erasure erases it, `speaker_derived_scrub` with the revisions to delete when it keeps
it. At the release the runners (`speaker_derived.release_erase`, `.release_scrub`) erase
the document whole while its head is still the judged revision, or purge those
revisions, and drop the namespace's cached answers. Their purges ask for the vector
purge themselves, so a release asks for no index rebuild of its own, which would count
the vectors of a document it keeps and leave its row waiting. One a writer revised during
the hold loses only the revisions up to the judged one, since the release cannot judge
the newer text, and its row is marked `kept`.
These rows count in no `held_skipped` or `waiting_on_holds` figure of the receipt; the
hold's own view lists them among the erasures waiting on it, and its release's dry run
counts them, since the release runs them. The receipt counts a released document in
`derived_erased` and lists one still waiting in `held_derived`, both only in namespaces
the caller administers, and never names or counts a kept one or one marked `kept`. Every
receipt of a saga that ran `speaker.derived` carries `held_sentence`, the same words for
every person; one that has not run it (a saga an earlier build ran, or one that has not
reached the step) answers no derived field.
Under the Postgres authority a release whose removal the privacy removal funnel refuses
over a head at a version ClickHouse does not hold fails that call of the runner with
`SpeakerHeadsUnpublished` ([steps](#steps)), and the rows of the call stay waiting for
the next pass; the same holds for the release of a row added from the identifier search.

A purge confirms a key only once its rows are gone, and the history and entity mutations
it sends are not waited for, so a decision with history takes two or three purge calls:
`speaker_decisions.purge` waits for the decision tables' mutations and calls again with
the keys left, for up to `PURGE_SETTLE_S` (30 seconds), then answers those still
unconfirmed (a mutation backlog, a busy fence, a content send that may land).

## Attribution opt-out

A namespace's attribution opt-out list
([namespaces and sharing](../features/namespaces-and-sharing.md#attribution-opt-out))
uses the same matching as an erasure (`speaker_match.match_turn_map` over the list's
hashes as one person, `server/knowledge/domain/attribution_optout.py`), and a different
rewrite: `speaker_text.relabel_turns` reads each matched turn's speaker as `Participant`
with `speaker_ref` -1, and removes the matched participants, renumbering the others'
refs and dropping their names from a Drive export's attendee line. No word, title or topic
changes, and a real participant named `Participant` is never tied to a ref.

| Write path                                            | Applies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ----------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A sync turn (`discussion_writes.write_item`)          | After the suppression, to a meeting map: the list the gate read for a recording or Drive source (`source_gate.open_gate`), else one read once a turn (`discussion_writes.turn_optout`). An unreadable list blocks a gated turn (`optout_unreadable`) and fails an ungated write, its item waiting.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| A transcript upload (`ingest_run`)                    | After the suppression, at conversion. An unreadable list fails the try, which is retried.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| The turn backfill (`turn_backfill`)                   | After the suppression, to each map it builds, the stored text staying as it is: a listed attendee who never spoke loses only their participant entry, and a map whose text the list would change is kept as it stands, its listed participants given no person keys, for the stored-map rewrite to relabel the text and the map (a held one at its release). An unreadable list fails the source's pass, its maps pending.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| A meeting moved in (`knowledge.move`)                 | A copy keeps its chunks, so the move stores the map as it was and starts the namespace's rewrite of stored maps once it answers.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| A stored map (`attribution_optout.rewrite_namespace`) | Right after the change is confirmed or a meeting is moved in, for 60 seconds, then by the source governance worker's opt-out leg: each free map of the namespace and its mirrors that names a listed person is stored again through `speaker_documents.store_rewrite` as `process:attribution-opt-out` unless a source owns it (audit cause `attribution_opt_out`, review route `internal:attribution-opt-out`, which no review policy refuses). Then the versions below every free head that no longer names a listed person while a version below does are purged, the run's rewrites and the heads a later write relabelled alike, a removal the governance journal records first (`namespace.attribution_opt_out`), each with a `knowledge.document.purged` row of `purge_cause` `attribution_opt_out` and `older_versions: true`. A rewrite whose purge waits on its publication to ClickHouse, or on a write since, is purged by the leg's next pass. A held map waits for its hold's release. |

The order matters: suppression runs first, so a person both erased and opted out loses
their turns; relabelled first, their turns would no longer match the suppressor. The
list's read uses sequential consistency, so a write right after a confirm applies it on
any replica. Removing a person from the list changes no stored map.

The list is JSON text on the namespace's registry row (`attribution_optout.encode`), as
`retrieval_defaults` and `proposal_policy` are, in a `String` column on ClickHouse and a
`text` column on the Postgres head. The registry's column map (`pg_registry.COLUMNS`)
mirrors scalars and string arrays between the two stores, so one encoding serves both and
the mirror without a conversion. The encoding is canonical (sorted keys, no spaces), so
the backstop's digest of the text changes exactly when the list does. No statement reads
an entry: the user erasure's step that blanks an adder (`namespaces.forget_optout_adder`)
decodes each listed namespace of the org in Python, blanks every list it reads, and fails
for one it cannot (a newer build's), so a later run reaches it.

## Exporting a person

`erasure.export` with `scope_type` `speaker` exports what Loom holds of one person, as the
requester reads it. Its `scope_value` is the request a preview's answer builds, whose
`preview_id` names the record the preview wrote
([what the preview writes](#what-the-preview-writes)). Whoever may preview those
namespaces may export it ([who may preview](#who-may-preview)), asked again on every page.
A namespace of the request the record no longer holds is listed in `unchecked`; a record
that holds none of them, or no person row, answers 409 `preview_stale`, and the person is
previewed again. A request that names an email, a member id or a speaker name the
record's person row does not hold answers 422 `preview_mismatch`: a saved preview file
edited to name someone else exports nothing of them.

The record decides what each section holds:

- `items`: each document the preview listed and the request keeps, with the person's
  passages alone: the turns the record lists, read from the document's current text and
  narrowed as the request narrows them. A document the store no longer holds is left out.
- `derived_rows` and `decisions`: the derived documents, memories and shadow rows that
  quote or name the person, and the decisions that quote them, in a namespace the
  requester administers, each once however many namespaces' items it was found from
  ([derived rows](#derived-rows)). A memory's text is its current head: under the
  Postgres memory authority the head the authority holds of the id ClickHouse found,
  since ClickHouse may trail it, so a row deleted or redacted there is left out.
- `added_rows`: the rows the requester added from the
  [identifier search](#rows-added-from-the-identifier-search) and kept. A row the
  preview's selection covers is in `items` already.
- `read_receipts`: the receipts the requester may see that name the person in the
  exported namespaces, by each email, each member id and email as an unmapped id, and
  every spelling the directory ties to a Loom user id of theirs.

A high-sensitivity memory in `derived_rows`, `decisions` or `added_rows` is served with
its value beside `sensitivity: high` and its key, id and version, and the page that serves
it writes a `memory.sensitive_read` row for it, as a read by key does. Each page's
`erasure.exported` row is filed under `-` with the request's preview id, namespaces and
identifier hashes; an org-wide audit read shows it only to a reader from whom none of
those namespaces is hidden and who reads every collection it names, as a person
erasure's request row.

The first page also answers `matched_ids`, each upstream id the preview matched in the
exported namespaces as its `kind`, `id_sha256` and the `step` that found it, never in
clear; `scope`, the namespaces exported and the Loom user ids whose per-user sections it
holds; `scope_sentence`, the fixed words of the requester's view and that copies outside
it are not exported; and `user_erasure_sentence`, what a user erasure erases besides. The
sentences are the same bytes whatever the person holds. The person's Loom user ids are
their emails a Loom principal holds, each as the user id its rows are written under (an
account's login handle where a verified email ties one). Whether an email is held can
read the org's whole ledger, so the first page reads them and every cursor it issues
carries them. The per-user sections (`memory`, `knowledge`, `conversations`,
`conversation_threads`, `agent_events`, `audit_log`) are in the export only for an
org-wide admin and a person who is a Loom user, each user's rows in turn; any other export
holds none, and its `scope.user_ids` is empty.

Every section pages as any export does
([exporting what Loom holds](../features/memory/retention-and-erasure.md#exporting-what-loom-holds)),
a person section in (namespace, key) order of the record. A recorded row that serves
nothing (left out by the request, outside the requester's reach, gone since) takes no
place on a page, so only a walk's last page is short, and it can be empty. A page ends at
`section_limit` served rows or once its text passes
`LOOM_ERASURE_EXPORT_CONVERSATION_MAX_BYTES`. Documents, derived rows, decisions and added
rows are loaded in chunks of at most 20, and no more than the page takes until a chunk
serves nothing; the next chunk then doubles, up to 20, past what the page takes. Of a
document only the person's passages are kept.
`loom erasure speaker export --preview-file FILE --out FILE` writes every page of the
export of a saved preview into one file, and the dashboard's confirmation step exports the
person it previewed the same way.

## Rolling upgrade

A speaker scope is written only once every live replica runs migration 380
(`machines.require_fleet`), the last check of the confirmation, which implies the
migrations each earlier build of the saga waited for: 261 knows the scope, and 276
(`read_receipts.MIGRATION_V2`) the receipt columns and the private store that
`speaker.receipts` erases, which a replica below it would skip on a resume while its
census passed with the receipts left. Until then `erasure.request` answers 503
`OVERLOADED`, reason `rollout_incomplete`, with the message `machines.ROLLOUT_INCOMPLETE`
and a retry in 30 seconds ([rolling upgrades](rolling-upgrades.md), rules 505 and 747). A
non-empty `reference` is written
only once every live replica runs migration 261, which stores it; until then the request
answers 503 `OVERLOADED` with its own message and a retry in 30 seconds. After a
rollback, a build N-1 reads an unfinished speaker saga as an unknown scope: memory intake
in the org waits until it abandons the saga, and N-1 applies no suppression entry
([rolling upgrades](rolling-upgrades.md), rule 386).

Every confirmation also waits for migration 445 (`scopes.PERSON_DECISION_MIGRATION`),
the first build that judges a decision version by version: a build below it would purge
a decision only an earlier version quotes, and refuses the `person_keys` every scope
holds. A preview record without the `preview_person_keys` row is refused `preview_stale`
before that wait ([decisions version by version](#decisions-version-by-version);
[rolling upgrades](rolling-upgrades.md), rule 887).

A confirmation whose preview record holds a derived document, memory or shadow row, in
any state (the step scrubs a kept row's earlier versions too), is accepted only once every
live replica runs migration 399 (`scopes.PERSON_DERIVED_MIGRATION`),
whose saga runs `speaker.derived`: a replica below it would resume the saga without the
step and pass its census with the rows left. Until then it answers the same 503
`rollout_incomplete`, erasing nothing; the preview is served meanwhile
([rolling upgrades](rolling-upgrades.md), rule 787). A replica below it has no gate: a
confirmation of such a preview that one accepts runs without the step, its receipt answers
no derived field, and the derived rows stay. A replica at 399 that resumes the saga before
it ends runs the step from the copied record; else a new erasure of the person erases
them.

A confirmation whose preview record keeps a row the requester added from the identifier
search, or whose request leaves one out, is accepted only once every live replica runs
migration 406 (`scopes.PERSON_ADDED_MIGRATION`, checked in `prepare` from the same read of
the record as the other checks, `speaker_added.require_rollout`), whose saga runs
`speaker.added` and reads the scope's added keys: a replica below it would resume the
saga without the step and pass its census with the rows left, or refuse the stored
scope. Until then it answers the same 503 `rollout_incomplete`, erasing nothing; the
preview and its added rows are served meanwhile ([rolling upgrades](rolling-upgrades.md),
rule 807). A confirmation that reaches an N-1 replica is refused there another way: N-1
hashes the record without its `+added` part, so for a preview whose record holds any added
row, even rows the erasure leaves (`covered_by_selection`, `not_erased_outside`,
`matched_name_only`), it answers 422 `preview_mismatch` and erases nothing; the same
request succeeds on N once the rollout ends.

A confirmation whose preview record holds a per-item derived row, in any state, or a copy
of the person's behind a mirror line the request includes (a `preview_doc` row in the
state `mirror` under that mirror, read only for the request's included mirrors), is
accepted only once every live replica runs migration 439
(`per_item_rows.PERSON_PER_ITEM_MIGRATION`, `handlers.require_per_item_rollout`): a
replica below it keeps a row built from a copy behind a line the request includes, and
one below migration 433 would also count a per-item row in the receipt's derived figures
and record it outside its reach with `per_item` = 0, for any admin of its namespace to
list. Until then
it answers the same 503 `rollout_incomplete`, erasing nothing; the preview is served
meanwhile, and a replica below it reads no `per_item` key of the record. Migration 430
adds `per_item`, default 0, and `mirror_line`, default '', to
`loom.speaker_outside_rows`, which N-1 writes with their defaults and never reads; a row
stored in a mirror that N-1 recorded is still per-item on N, and counts on no line. After
a rollback N-1 reads none of the per-item marks: its preview lists and counts the rows N
recorded there with `per_item` = 1, as it lists any row left outside, to any admin of
their namespace; its receipt names a held per-item document in `held_derived` to any
admin of its namespace while the document waits, and counts its release in
`derived_erased`; and a saga it resumes counts per-item rows in `derived_erased`,
`derived_scrubbed`, `derived_outside_scope` and `outside_left`, and a replay it runs
after a restore writes the rows it left outside again with `per_item` = 0
([rolling upgrades](rolling-upgrades.md), rule 868).

A preview searches the person's copies behind a mirror line only once every live replica
runs migration 439, and until then records no copy, as N-1's preview, which searches them
once every replica runs migration 433, records none. N-1 records a row built only from
copies `mirrored`, which N judges as any row built from copies and lets cover no added
row, as it does a row it records `from_copies`; after a rollback N-1 reads no such mark,
and a key N recorded with it reads `covered_by_selection` to a later call of its
identifier search. N-1's saga takes no copy for a source it erases, so it would
keep a row built from a copy behind a line the request includes: every such row is
per-item, and a record N wrote holds the copy's `mirror` row besides, so a confirmation of
it waits for migration 439 either way. N-1 reads no `mirror` row: its
reads of a record go by the scope's namespaces, and it copies no mirror's rows into its
saga. N-1's export takes no `include_per_item`: it serves the per-item rows its checks
admit whatever the request sends. Migration 439 has no statement. After a rollback a saga
N-1 resumes keeps a row built only from copies that N had not judged yet.

Migration 403 adds `loom.speaker_outside_rows`, which only build N reads and writes. A
build N-1 records no copy left outside and lists none; a saga it resumes leaves the rows N
recorded unjudged, and a later preview on N lists them again, and a step it runs adds
nothing to `detail.outside_recorded` and keeps what N noted there. N-1's
`erasure.status` and `erasure.list` ignore `detail.reached`, so an admin of a namespace a
saga reached past its scope sees the receipt only on N until the rollout ends: it fails
closed. N-1's namespace and user erasures have no `speaker_outside_rows.delete` step: they
leave the table's rows of the namespace, or those whose key names the user (keys, document
addresses, person hashes), which N's later previews keep listing. Run the erasure again
once N serves. No gate is needed ([rolling upgrades](rolling-upgrades.md), rule 796).

The preview record needs no migration: it is rows of a table both builds hold, under a
preview id no N-1 reader asks for. A confirmation on build N of a preview build N-1 took
finds no record and answers 409 `preview_stale`: preview again. A request built on N sent
to N-1 names a `preview_id` key N-1 does not know and answers 422; the client previews on
N-1 again or waits for the rollout. A client older than N (a dashboard tab loaded before
the deploy, an earlier CLI or SDK) builds a request with no `preview_id` from any preview:
N answers 409 `preview_stale`, and the message says to reload the dashboard or upgrade
the CLI or SDK before previewing again, since a preview from the same client would build
the same request. A scope N-1 stored has no `preview_id` and lists every selected
document, which N's saga reads as is. An N saga resumed by N-1 fails on the
unknown key and N's `loom erasure-re-verify --resume` finishes it. N-1's `erasure.status`
reads the same key as an unreadable scope and shows the erasure only to an org-wide admin,
so a namespace admin reads the status of an erasure N started only on N until the rollout
ends: it fails closed and names nothing. N-1's `erasure.list` reads the namespaces without
the parser and lists the erasure, as N does, to an admin of a namespace it names whose
view reaches them all ([rolling upgrades](rolling-upgrades.md), rule 539).

The upstream ids, change-history rows and mirror lines need no migration. A build N-1
refuses `identifiers.upstream_ids` and `identifiers.left_out_slack_user_ids` with 422,
since its identifiers take no unknown key; N's clients send them only when set. N-1
answers no `matched_ids`, `code_rows`, `mirrors`, `search_forms` or `role`, and N's
dashboard, CLI and SDK builder read their absence as nothing matched there. N-1's request
builders read only `resolved`, which every block the chat member ids key lists in full,
so a request they build from N's answer names every id a listed document was matched by;
N-1's dashboard and CLI print those lines once per such block, an id only a stored map
holds with an empty workspace ("in the Slack workspace ."). N-1 ignores a participant's
`edits_unattributed` key, which a page store's maps set, and its speaker reads admit no
page of a page store, so a person erasure previewed or run on N-1 during the roll misses
those pages ([rolling upgrades](rolling-upgrades.md), rule 748). The Rust SDK's unchecked
reasons are a closed enum: N's crate fails to parse N-1's `mirrored_source`, and N-1's
crate the reasons N added, so Rust clients are upgraded with the server
([rolling upgrades](rolling-upgrades.md), rule 581). A build N-1 of the release whose
preview takes tracker and wiki user ids refuses a `linear` or `notion` upstream id with
422 and reads `github:id:<n>` as a login, which no history row writes, so a preview of
those ids is run on N; the request, its saga and its keep-out entries key by any
upstream id on both builds ([rolling upgrades](rolling-upgrades.md), rule 773).

Migration 392 (`scopes.UNNAMED_LABEL_MIGRATION`, no statement) marks the build that lists
and selects under `(unnamed)` the person's turns that carry no label and a participant
entry of theirs with no name and no turn. A build N-1 lists such a document with no name,
selects nothing by that label in its saga and does not count those turns or entries in
its census. So a confirmation that selects `(unnamed)` in a document answers 503
`OVERLOADED`, reason `rollout_incomplete`, until every live replica runs 392, erasing
nothing. A confirmation N-1 answers, and a saga N-1 finishes after a rollback below 392,
leave those turns and entries. After such a rollback an N-1 write does not apply a
narrowed document's `(unnamed)` selection either: the keep-out entry holds the labels an
admin kept selected as name hashes, and N-1 selects a turn with no label, or an entry
with no name, by none of them, so the next sync of a document whose selection kept
`(unnamed)` beside narrowing its names writes the person's unlabelled turns and nameless
entry back. A document that was not narrowed is kept out in full on both builds. In each
case, preview and erase the person again once every replica runs N.

Migration 327 (`scopes.PERSON_SOURCES_MIGRATION`, no statement) marks the build whose
confirmation takes `identifiers.upstream_ids` and `mirrors` and accepts a passage its
source removed since the preview, and whose saga writes `uid_sha256`, strips the code rows
(`speaker.code_rows`), rewrites an included mirror's copies and purges the copies of a
removed passage. A build N-1 parses no stored scope that holds either key, refuses a
removed passage as `preview_stale`, has no `speaker.code_rows` step, and ignores an
entry's upstream ids and the `erased` and `already_removed` items. Every request waits for
migration 380, which implies 327, and answers 503 `OVERLOADED`, reason
`rollout_incomplete`, until every live replica runs it, erasing nothing and writing no
hash. A saga N-1 resumes runs N-1's own steps, skipping those completed, and never reads a
step name it lacks: it fails closed on a scope with either key, which N's
`loom erasure-re-verify --resume` finishes, and finishes any other as its own, where
`speaker.code_rows` has no login to strip by. A rollback below 327 while a saga whose
confirmation accepted a removed passage runs lets N-1 finish it without purging that
passage's copies, which N-1's census does not count, and after any rollback below 327
N-1's release runner finds no entry for a held copy in an included mirror and ends its
wait with the copy left: preview and erase the person again once every replica runs N.
`speaker.suppress` also checks migration 296, which 327 implies, before it writes
`uid_sha256`. The confirmation's stale check reads each `preview_doc` turn's `id` and the
`preview_runs` row's `by_turn`; a record an earlier build wrote holds neither, so a
passage of it gone from its document reads as changed, and the confirmation answers 409
`preview_stale`: preview again. After a rollback below the build that runs migration 296,
an entry's upstream ids keep nothing out, so the runbook's check before a rollback stops
one while an active entry holds them
([upgrades](../operations/upgrades.md#rolling-back-below-the-keep-out-of-upstream-ids);
[rolling upgrades](rolling-upgrades.md), the rule for a person erasure by upstream ids and
mirrors).

Migration 371 (`scopes.MIRROR_VERSIONS_MIGRATION`, no statement) marks the build whose
saga reads an included mirror by every stored version (S6a), records `erased` a mirror
document whose head no longer holds the person, and whose census counts one it did not
record. A build N-1 reads a mirror by its heads alone, so it would leave the versions
below a head edited or deleted since the preview and its census would not count them.
Every confirmation waits for migration 380, which implies 371, and a stored scope that
includes a mirror also holds `mirror_versions: true`, a key N-1's parser refuses: a saga N
started that N-1 resumes fails before any step, and N's `loom erasure-re-verify --resume`
finishes it. A scope N-1 stored with an included mirror parses on N, and a saga of it N
resumes reads the mirror by every version from the step it resumes at; its census, which
ends every run, counts what a step N-1 completed left there, and the next resume runs that
step again. If N-1 then runs its `speaker.purge_versions`, it purges the documents N
recorded `erased` there but leaves them out of the mirror line's count. N-1's release
runner judges a held mirror document N recorded `erased` by every match: it rewrites a
head that names the person by a name alone, and removes such a head for good when deleted,
as it removes any deleted head written there during the hold. It leaves a held deleted
head that holds no turn or participant of the person and that no `erased` record names,
such as one held for its title alone or one written during the hold over a document held,
with every row below it. N keeps a head that names the person by a name alone, or a
deleted head written during the hold that does not hold them, and purges only the rows
below it; it removes one held for its title. A saga a build before 371 completed with a
mirror included may have left such versions: once N serves alone,
`loom erasure-re-verify --completed-since <time> --resume` counts them and runs the steps
that own them again ([rolling upgrades](rolling-upgrades.md), rule 728).

Migration 380 (`scopes.SCOPE_VERSIONS_MIGRATION`, no statement) marks the build that
judges a decision at the revision it was mined from and reads each scope namespace past
the listed documents by every stored version. Its `speaker.decisions`, its
`speaker.rewrite` before it records a document `erased`, its `speaker.purge_versions`
before each purge and its release runner read the stored map of each revision below a
document's head, or of every revision of one with no head, that a served decision edge
cites, and judge a decision by the person's turns there; its saga reads each scope
namespace past the listed documents by every stored version (S6a), records `erased` a
document there whose head no longer holds the person, names them by a name alone or has
none, and its census counts one it did not record. A build N-1 judges a decision against
the head alone, its `speaker.decisions` reads an included mirror by its heads, and its
saga reads a scope namespace by its heads, so a saga it runs leaves a decision whose
quote is the person's turn in a version below a head, which no census key of either build
counts and, once `speaker.purge_versions` took that version, no later erasure finds; it
would also leave the versions below a head that stopped naming the person before the
preview, and its census would not count them. Migration 380 gates both: every
confirmation answers 503 `OVERLOADED`, reason `rollout_incomplete`, until every live
replica runs 380, which implies 371, 327, 276 and 261, and every scope it stores holds
`scope_versions: true`, a key N-1's parser refuses: a saga N started that N-1 resumes
fails before any step, N's `loom erasure-re-verify --resume` finishes it, and N-1's
`erasure.status` and `erasure.list` read the scope as unreadable and show the erasure to
an org-wide admin only. A scope N-1 stored parses on N, and a saga of it N resumes reads
the scope's namespaces by every version from the step it resumes at. Its census counts a
document a step N-1 completed left there and reopens `speaker.rewrite`, and N judges the
decisions below the head of each document before it records it `erased` and before each
of its purges, whichever build recorded the document: a decision N-1's
`speaker.decisions` judged at the head alone is judged below it too. If N-1 then runs its
`speaker.purge_versions`, it purges the documents N recorded `erased`, counts them in
`copies_purged` and judges no decision below a head; what it leaves is what N-1 alone
leaves, a decision below the head of a document a step judged at the head alone, since N
judged the decisions of each document it recorded `erased`, which N-1 alone never finds.
The items either build records keep their shape, N's `decision_outside` items go unread
by N-1, and each build purges the decision keys the other recorded. After a rollback,
N-1's release runner judges a held document N recorded `erased` by every match, a name
alone included: it rewrites a live head that names the person by a name alone, which N
keeps, and removes for good such a deleted head, which N recorded with `deleted: false`
and keeps; and it purges the versions below a released head, or every row of one with
none, having judged its decisions at the head alone. A saga a build before 380 completed
may have left such versions: once N serves alone,
`loom erasure-re-verify --completed-since <time> --resume` counts them and runs the steps
that own them again, which judge their decisions first; a decision whose version a build
before 380 purged is found by no build ([rolling upgrades](rolling-upgrades.md), rule
747).

`erasure.suppressions_list` and `erasure.suppressions_remove` need no migration. A build
N-1 answers both as an unknown operation; it reads only `state = 'active'` entries, so a
removal applies on both builds ([rolling upgrades](rolling-upgrades.md), rule 390).

Migration 296 adds the keep-out columns with empty defaults. They are read and not
written, so every entry applies alike on build N-1 and N. Every writer that applies the
keep-out reads them (a sync write of any kind, a source worker's put, a move, an upload
and the GitHub change-history pass); a held put is answered `unchanged`, which every
worker handles. The direct write ops apply no keep-out on either build. A build N-1 reads
entries by column name and ignores the keep-out columns, and caps a namespace at its own
10,000 entries, so `erasure_keep_out_max_entries` above 10,000 is refused at save (409
`fleet_not_ready`) until every live replica runs migration 296
(`setting_gates.FLEET_GATED`). A removal writes the next version from the row as read,
carrying every column; an N-1 removal writes the columns it lists, and the keep-out
columns keep their empty default. A participant's `store_kind` is a key of
`discussion_turns.participants` that N-1 ignores. Before a rollback to N-1, every
namespace is brought to 10,000 active entries or fewer (`erasure.suppressions_remove`):
N-1 reads a longer list as unreadable, which stops that namespace's discussion writes and
every gated sync turn there until entries are removed
([rolling upgrades](rolling-upgrades.md), rule 531).

Migration 395 adds the turn maps' `person_keys` column, which S10 reads, with an empty
default. No participant's keys are written until every live replica runs it, so while
build N-1 serves, S10 finds nothing and the record holds no `preview_identified` row: a
confirmation N-1 answers, which reads no such row, loses no id. N-1 ignores a
participant's `person_keys` key and reads a scope N stored with recorded ids added as any
other ([rolling upgrades](rolling-upgrades.md), rule 779).

The `speaker` export scope, `cursor` and `last_cursor` need no migration: they read the
preview record and tables both builds hold. A build N-1 answers the `speaker` scope 422 as
unknown, and ignores `cursor`, names it in `ignored_args` and answers the first page again.
A first page N-1 answers holds no `as_of` and no `read_receipts`, and cuts a section at
`section_limit` with `truncated` and names no `next`. N's CLI, SDK and dashboard read
either answer as not applied, a first page with no `as_of` even when it cut nothing: they
write none of its rows and discard the file, so no file holds a page twice or misses the
rows past a cut or the read receipts, and the export is started again once the rollout
ends ([rolling upgrades](rolling-upgrades.md), rule 814).
