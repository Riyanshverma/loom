# Discussion contract

A meeting transcript or a chat is text to search like any document, and also a record of
who said what, and when. Loom stores that record beside the document as a **turn map**:
one row per revision of the document, holding each turn's speaker, its offsets into the
recording, its UTC time and its char range in the text. The text stays byte for byte what
the store gave: the map points into it and never rewrites it.

This page describes the contract (`server/knowledge/domain/discussion.py`), where a map
is stored (`loom.discussion_turns`), how writes keep it beside its document, and how a
read serves it. The sources that write maps are in
[document sources](document-sources.md).

## Items and turns

A discussion document has a kind:

| Kind      | Documents                                                                                                          | Test                                                                                                           |
| --------- | ------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `meeting` | a transcript: a Zoom recording's, a recognized Meet export, an upload; a page store's page holding a meeting block | `ingested_format` is `transcript`, or `source_kind` is `notion` and `source_item_type` is `meeting_transcript` |
| `chat`    | a Slack thread or channel-day, an issue with its comments, or an email thread                                      | `source_kind` is `slack`, or `source_item_type` is `issue_thread` or `email_thread`                            |

`discussion_kind(metadata)` is the one test of whether a document is a discussion, and
`DISCUSSION_DOC_SQL` the same test on a stored row; any other document reads no
`discussion` field. Every other page of a page store has a map too, with one turn per run
of blocks that one person or integration created and no speaker labels. Its hits read no
`discussion` field; only the speaker reads use its map, since they take every
turn-mapped document (`turn_mapped_doc`, `TURN_MAPPED_DOC_SQL`). A meeting page's summary
is one turn of the platform's assistant (`author_kind` `agent`), each labelled paragraph
of its transcript a turn of the speaker named, and its notes their blocks' creators'
turns, all at `section` precision.

A **turn** is one speaker's contiguous speech, or one chat message. In an issue thread
the issue's body is one turn, cited by the issue's link, and each comment is one more,
cited by its own link when the tracker gives one. In an [email thread](#email-threads)
each message is one turn, cited by its own link when the mail store gives one. A turn
holds:

- `speaker`: the label the text shows, `''` when the store gives none, and
  `speaker_ref`, the index of the one participant whose name is the label's (`-1` for
  none or several: a name never decides between two people);
- `author_kind`: who wrote it, `person`, `bot` (an integration, app or webhook account)
  or `agent`, and `''` when the store does not say: a meeting's turns, and every turn of
  a map written before the kind was kept. A chat message carrying a bot id or the bot
  subtype, or posted by a member the store's user record calls a bot, is `bot`;
- `offset_start_ms` and `offset_end_ms`: milliseconds from the start of the turn's own
  recording file, and `recording_file`, which file (from 1). A meeting recorded in one
  file has `recording_file` 1 and `recording_files` 1; a chat and a Meet export have 0;
- `said_at`: the UTC time, a chat message's own time or the recording start plus the
  offset when the start is known;
- `char_start` and `char_end`: the turn's paragraph in the document's text, speaker label
  included, end exclusive;
- `permalink`: a chat message's link in its store;
- `asr_confidence`: the transcript vendor's confidence for the turn, 0 to 1 (the mean of
  its scored words, else of its cues' scores weighted by their length); `null` when the
  format gives none, as Zoom's and Meet's do.

Per revision the map also holds the item's time, its participants (name, email, store
id, `non_human` for a bot, app, integration or webhook account, `email_verified` when the
store attests the email, and `person_keys`, the person keys of its own verified
identifiers), the meeting's topic, the recording start and a passcode-free recording
link. The map is the one home of these fields: the document's metadata carries none of
them. `non_human`, `email_verified` and `person_keys` are identity data: no read serves
them, and none is a speaker key. The row's `person_keys` column holds the union of its
participants' keys, which a speaker preview reads
([person identities](entity-identity.md#person-identities)).

How precisely a turn is placed in time is the map's `time_precision`:

| Precision | Meaning                                | Offsets       | Who writes it                                                        |
| --------- | -------------------------------------- | ------------- | -------------------------------------------------------------------- |
| `turn`    | each turn's own start and end          | start and end | a Zoom transcript (WebVTT cues), a transcript upload                 |
| `marker`  | the time marker above the turn         | start only    | a recognized Meet export (`### 00:05:00` headings)                   |
| `section` | only the transcript's 5-minute section | none          | a meeting whose turns cannot be placed, and any revision with no map |

Offsets read as people say them (`offset_text`): `12:34 into the recording`,
`12:34 into the meeting` at a Meet export's markers, or `0:05 into recording 2 of 2` for
a meeting recorded in several files, each of which plays from 0:00.

### Char offsets count code points

Every char range counts Unicode code points of the document text, as Python indexes a
string: never UTF-16 units or bytes. A Meet export ends with an emoji and a chat holds
many, so a client that slices with UTF-16 indices drifts after the first one. The
dashboard slices with `codePointSlice` (`frontend/src/lib/discussion.ts`); the Python
SDK and CLI index the string directly.

### Transcript text

A Zoom transcript's text is `transcript_markdown`: sections of five minutes, each a
`# mm:ss–mm:ss: <first words>` heading, then one paragraph per run of one speaker
(`<speaker>: <texts>`, escaped when it would read as Markdown structure).
`layout_transcript` renders that text once and records where each run and cue sits in
it, so the turns of `recording_turn_map` are exactly its paragraphs. A transcript upload
is laid out the same way (`server/knowledge/domain/transcript_upload.py`): a `.vtt` file
through `recording_turn_map` itself, so it reads exactly as the same file synced from
Zoom, and a `.transcript.json` file from its turns. A Meet export is stored as exported;
`drive_export_turn_map` finds its paragraphs without rewriting it, and answers no map for
a text it does not recognize, which is then written with a `section` map.

### Email threads

The mail composer (`server/knowledge/domain/kinds/mail.py`) groups messages into threads
and composes each thread as one document with a turn map;
`server/knowledge/domain/mail_upload.py` reads an `.eml` file as one message and an
mboxrd `.mbox` file as its messages, at most 50,000 of them. A message's send time is
its `Date`, or for an mbox message without a readable one, the date of its `From ` line,
read as UTC when it names no zone. A message's text is its plain-text body. A message
sent only as HTML keeps that body as received, and the document extractor reads it as
text before the thread is composed: the server parses no markup, and the composer
refuses a message whose HTML body was not read.

- **Threads.** A message joins the upstream's conversation when it names one (thread key
  `c:<conversation id>`). Any other message joins the thread of the message it answers, by
  `In-Reply-To`, else by the last of its `References` read with it, when the two were sent
  at most `LOOM_KNOWLEDGE_MAIL_THREAD_WINDOW_DAYS` apart, in either order, since a
  sender's clock can date a reply before the message it answers; else it starts a thread
  keyed `r:<its message id>`, as a forward does whatever it references. A message read
  twice counts once.
- **Automated mail.** A message with `Auto-Submitted` other than `no`, an `X-Autoreply`
  or `X-Autorespond` header, a no-reply or mailer address, or a delivery report
  (`multipart/report`) is automated, and so is bulk or junk mail (`Precedence`) in a
  thread where nobody answered. `Precedence: list` marks nothing: a list manager stamps
  it on every post it relays, a person's included, so a list archive keeps a post nobody
  answered. A later message with none of those automated marks answers when it is no
  bulk mail, or when it replies to the thread from a sender other than the first
  message's, as an answer relayed by a list that marks its posts bulk does; two notices
  of one sender in one thread are both automated. By default automated mail is left out
  and counted; a thread of only automated mail makes no document. Threaded with
  `automated_senders: include`, it is kept as a bot's turn.
- **Turns.** The text is `# <subject>` (without reply prefixes), a `Participants:` line
  with every sender and visible recipient (never a blind copy), then per message, oldest
  first, `<name> <address> wrote at <UTC time>:` over the message's own text and a line
  naming its attachments with their sizes. Each block is one turn: the sender's name,
  the send time, the message's link, and the sender's address as the participant's
  email, which the speaker erasure matches. Attachment content is never read, so an
  attachment's text is not searchable. An encrypted body keeps its turn with the line
  `Body not stored: the message is encrypted.`, and a body the source's terms leave out
  with `Body not stored: the sender is outside the organization.` A part's item time is
  its last message's send time, as an issue thread's is its last update.
- **Stripping.** A message's own text is its body without the history it quotes: the
  copy of the message it answers that ends the body (words compared whole, so a
  rewrapped copy matches), with the `From:` and `Sent:` lines above it; everything from
  a forwarded or original-message separator, or from a reply header
  (`On <when>, <who> wrote:`) that no inline answer follows, where text below a
  signature delimiter or a rule line (a list's footer) is no answer; trailing `>` lines;
  and in a bottom post, the reply header and the one quoted block under it, above the
  answer. An inline reply, whose quotes and answers alternate more than once, keeps
  both. A copy that no `From:` line names counts only when it holds every word of the
  message it answers and stands below text of the message's own: a sign-off two messages
  share is no copy, and neither is a `+1` that answers a `+1`. The last lines a body
  shares with the message it answers, such as a footer or a disclaimer that a list or a
  gateway adds to both, go with the history above them, and stay when there is none.
  Then everything after the signature delimiter `-- ` goes. Only a body's first 200,000
  characters are read. A message left with nothing says `(no new text)`, and the lines
  of text left out are counted as the thread's stripped quotes. A message is stripped
  against the one it answers, in its part or an earlier one, else against the message
  before it, which for a continuation's first message is the last of the part before.
- **Continuations.** A thread past `LOOM_KNOWLEDGE_MAIL_MESSAGES_PER_THREAD_MAX`
  messages, or whose messages span more than the window from a part's first, continues in
  a further part whose head names the part before it (`Continues: <thread key>#<part>`).
  Past the document bound, the oldest messages after the first leave the text and one line
  counts them, as in an issue thread.

### Low-confidence spans

A transcript whose vendor scored its words (a `.transcript.json` upload) keeps the
scores beside the text, which they never change: the map's `low_confidence` holds
`(char_start, char_end, score, offset_ms)` for each run of words scored below
`LOOM_KNOWLEDGE_TRANSCRIPT_LOW_CONFIDENCE`, and `confidence_available` says whether the
transcript gave any score. A word is placed on the original text, as written or ignoring
case one character for one (`re.IGNORECASE`), never on a case-folded copy, whose
lengths differ (`ß` folds to two characters); a word the text does not hold is skipped.
Words with only whitespace between them are one span, with the lowest score and the first
word's offset. A turn scored with no words is one span over its text. The spans are made
when the transcript is stored, so a new threshold applies to later uploads only.
Reads serve them as `low_confidence_spans`, counted as the turns' ranges are; agent text
prints them on a line after the passage, `loom docs cat --turns` under each turn, and the
Documents page marks them in place with a hidden note for screen readers and a visible line under
the text.

### Machine transcripts

A transcript Loom made from an audio or video upload
([audio and video uploads](../features/knowledge.md#audio-and-video-uploads)) names its
transcriber in the document's metadata (`transcribed_by`: `backend`, `model` and `lost`, what
the transcript lacks among `speakers`, `word_times`, `word_confidence` and `visual`).
`knowledge.get`'s `discussion` and every hit's serve it as `transcribed_by`, null for a
store's transcript and for an uploaded one, whose own `transcribed_by` metadata the ingest
drops. Only an audio or video document serves it: the transcribe stage alone writes one, and
the same key in another document's metadata, which a writer may set, is never served.

## Sources and items

A store of meetings or chats is read through the `DiscussionSource` contract:

- `list_items(since)` answers an `ItemMeta` for each item the store lists;
- `fetch(meta)` answers the item as a `DiscussionItem`: its meta, title, text, turn map
  and the document's extra metadata;
- `gone(address)` answers `True` only on positive evidence that the store deleted the
  item, `False` while the store still has it, and `None` when it cannot tell (401, 403,
  429, a 5xx or a timeout): a refusal or an outage is never evidence of a delete.

`ItemMeta` is what a listing and a per-item read say of one item before its text is
fetched:

| Fields                                                             | What they hold                                                                                                                                            |
| ------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `item_id`, `address`, `item_type`                                  | the store's id, the document's address, and `meeting_transcript`, `slack_thread`, `slack_channel_day`, `issue_thread`, `email_thread` or `other_document` |
| `item_time`, `starts_at`                                           | when the item happened and a meeting instance's start; a meeting copy is created at its start                                                             |
| `title`, `topic`                                                   | the document's title and the meeting's topic as the store names it, `''` for none                                                                         |
| `participant_emails`, `participant_slack_ids`, `participant_names` | who took part, as the store names them                                                                                                                    |
| `participants_known`                                               | whether the store has participant data for the item (below)                                                                                               |
| `meeting_id`, `channel_id`, `thread_ts`, `reactions`               | the store's own keys of the item, and a chat's first message's reactions                                                                                  |
| `first_line`, `item_rules_only`                                    | a chat's first 200 characters, and true for a channel-day judged by item rules alone; neither is stored                                                   |

`participants_known` is true when the participant fields hold the store's participant
data. A store sets it false when it has none for the credential: none readable, none
kept, or a refusal other than 401 and 429. A participants read that gets no answer (a
5xx, a timeout) raises instead, so a failed read is never taken for an item without
participants.

Who sets them: the recording source's listing (`listing_meta`) sets the item id, the
address, the title `Meeting <meeting id> <start time>`, the meeting id, and the
instance's start as `item_time` and `starts_at`; a listing names no participant, so
`participants_known` is false. Before the transcript is read,
`ZoomDiscussionSource.describe` adds the instance's topic, from the instance's own read
for a source of listed meeting ids and from the dated listing, which already carries it
with the share link and the transcript files, for a source read by scope; and, when the
token holds a participants scope, its past participants (`participants_known` true,
and false without the scope or on a refusal). A new instance is then titled
`<topic> · <start> UTC`, while a stored one keeps its title. A recognized Meet export's meta comes
from its own map after the fetch: its topic, its attendees' names (`participants_known`
when it names any) and its last change as `item_time`.

A `DiscussionItem`'s `metadata` holds the store's `source_*` keys and conversion keys
such as `text_sha256`, and never a link, a topic, message text or a participant id. A
recording link, the topic and the participants live in the turn map alone. A Zoom
instance adds one key, `source_meeting_id`, its numeric meeting id, which keeps
through later edits as every `source_*` key does. A transcript stored without it keeps
none; `sources.meeting_id_of` then reads the id from its
`Meeting <meeting id> <start time>` title. `ZoomDiscussionSource`
(`source_sync_recording`) is the contract's reference implementation.

## Storage

`loom.discussion_turns` (migration `247_discussion_turns.sql`) is a
`ReplacingMergeTree(version)` ordered by `(org, namespace, source_uri, revision)`: one
row per revision, its turns as parallel arrays in turn order (`turn_speaker`,
`turn_start_ms`, `turn_char_start`, ...). A read names the revision it serves, so a page
of turns always describes the text served beside it. Rows run to tens of kilobytes for an
hour's meeting, so the table keeps granules of 16 rows: a keyed read reads one granule of
each column it takes. `speaker_keys` (below) carries a bloom index. Each row copies its
document row's identity tuple, so an upload carries its uploader's `user_id`.

`knowledge.get` reads the map once the document's row is read, beside its marks, and
with the same read-your-writes consistency as the row: a replica that has a revision's
row but not yet its map would read a revision just written as `section`. Without
`include_turns` it reads the header columns (one row of under 1 KB); with it, the turn
arrays too (about 40 KB for a 600-turn hour). On a replicated store that consistency
costs a second Keeper round trip after the row read's, so the request is priced as the
`discussion` or `turns` shape (`OP_SHAPE_BUDGETS_P99_MS`), not by the op's 30 ms budget.

`turn_author_kind` (migration `285_discussion_turn_author_kind.sql`) holds each turn's
author kind. A row whose array is not as long as `turn_speaker`, such as the default `[]`
of a row a build without the column wrote, reads `''` for every turn, and a kind the
reading build does not know reads `''`; the document's next write fills the array. The
`participants` JSON holds `non_human: true` only for such a participant,
`email_verified: true` only for a verified email, and `person_keys` only for a
participant that has keys, so a map without them is written byte for byte as a map
without the keys.

## Writes

A map is written after its document row, at the revision the row landed as, by the
write that stored the row:

- A source sync writes a meeting item only through `discussion_writes.write_item`, which
  hands the item's text, title, metadata and map to `source_sync.write_document`. A
  meeting copy is created at the meeting's start (`source_created_at`) and modified when
  its last transcript file completed (`source_modified_at`, the start when no file says);
  its revision stays the start, so a copy is rewritten only when it changes. A Meet
  export's source date is its last change. Before the document write, after the speaker
  suppression and the attribution opt-out, `write_item` stamps each participant's person
  identity from the participant's verified email and, while the source's identity stream
  is on, the record its upstream id names in that stream
  ([person identities](entity-identity.md#person-identities)).
- `writes.commit_text` writes the map once the row is in, under the source's claim. A
  commit that answers `PUBLICATION_PENDING`, or a row in whose older versions were not
  retired, has its row in: the map is written from the same row before the error goes
  on.
- A write of a discussion head's own text again (a reindex, `loom rechunk`, an upsert or
  bulk add of the same text) carries the head's map to the new revision
  (`carried_maps`): the text is unchanged, so the turns sit where they did. The map is
  read as the head was, as an own write, so a head written a moment before is not
  carried without its map. A changed text, another kind or a head with no map carries
  nothing.
- `knowledge.move` writes the copy's map at its own key under both claims, and takes it
  back with the copy. An earlier move's whole copy left without its map gets it before
  the source's delete, or the source stays.
- A transcript upload's ingest job writes the map after the document row and before the
  row's effects. A map that did not land is written by the job's next step from the
  original converted again and relabelled by the namespace's attribution opt-out list, at
  `section` precision when the conversion no longer gives the stored text; a transient
  failure puts the job back to wait (`turn_map_retrying`, one attempt spent), and past its
  attempts the job ends with no map; an audio or video job whose opt-out list cannot be
  read waits the same way, its attempt refunded. The waiting job keeps the revision it
  published on its own row, so a later write of the source in the meantime is never
  written over: the job ends with no map and publishes nothing again. Uploads have no
  backfill, so this retry is their only one.

The map a write stores also shapes its windows: each window holds whole turns and its
context ends with the speakers it holds
([turn-snapped windows](chunking.md#turn-snapped-windows)). A write of a head's own text
reads the head's map once, before the source's claim, and plans its windows by it; under
the claim it stores that map, and reads the head's again only when another write moved
the head since.

A map write that fails never fails the stored document: it is counted `deferred` on
`loom.knowledge.turn_map.writes` and logged, and the document reads `section` until it is
written again or, for a Zoom or Drive source's transcript, the backfill maps it. A page
store's turn reads a page whose copy has no map at its revision again at its next listing
(`source_sync_notion.stored_pages`), since its blocks' authors are not in its text. Only a
move, which takes its copy back on a failure, raises it.

### Backfill

`discussion_turn_backfill` (`server/knowledge/app/turn_backfill.py`) gives a source's
transcript with no map at its live revision (one an older build wrote, or one whose map
write was deferred) the map of that revision, and writes nothing else: no document row,
chunk, title, metadata or decision changes, so no citation turns stale and nothing is
mined again. It runs every 10 minutes with the sync (`LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED`)
over the served Zoom sources and the Drive sources the sync serves or mirrors, each
under the lease its sync turn takes, so the sync and the backfill never write one source
at once.

- A Zoom transcript is read again from the store (its recording, participants and every
  transcript file), at most 20 a source a pass, and rendered as the sync renders it. Its
  map is written only when that text equals the stored text byte for byte, or, for a
  transcript stored from its first file alone, when the first file's render does.
  `section` goes at once to a transcript the store no longer has (no recording or
  transcript, a download that answers 404, a file off the store's hosts or past the size
  bound) and to one whose text the store changed since. Any other failed read counts one
  try against the revision and the source goes on; at five tries the transcript gets
  `section`, never a map without its participants. A refused read (403, 400, 422) counts
  a try and stops the source for the pass, the next pass starting after that transcript:
  a credential that lost its recording scope is refused for every recording, and each
  transcript gets one try a lap, so none reads `section` before about four laps (121
  passes with 30 waiting). A rate limit or a 401 stops the source before the transcript
  and counts nothing. The map holds the recording link only once the source's sync
  state says links may be stored. The render and its map date the transcript at its
  meeting's start: the copy's creation time, else, for a copy an older build wrote, its
  source date.
- A Drive Meet export is mapped from its stored text, at most 200 a source a pass:
  `marker` when Loom recognizes the export, `section` otherwise.
- After the speaker suppression, the namespace's attribution opt-out list applies to a
  meeting map, and the stored text stays as it is: an attendee on the list who never
  spoke loses only their participant entry, and a map whose text the list would change
  is kept as it stands, for the stored-map opt-out rewrite to relabel the text and the
  map ([speaker erasure](speaker-erasure.md#attribution-opt-out)). The maps are then
  stamped with their participants' person identities before the insert, but for the
  listed participants of a map kept as it stands, who get no keys.
- The pending transcripts are read with sequential consistency, so a map the sync just
  wrote does not read as missing and get a second map at its key; a source's maps go in
  one insert. Its state (a cursor, the tries of each revision, and the documents'
  highest version once none was pending) is a `loom.code_index_state` row keyed
  `discussion_turn_backfill:<name>`: while the documents' highest version is unchanged, a
  settled source costs two keyed reads a pass. The state keeps the tries of at most
  1,000 revisions; past that the smallest address the pass has not tried yet is dropped,
  so while more keep failing the largest go on counting to five. A pass whose sources
  failed for most of the orgs it serves notes a failure, as a sync pass does. A mirrored
  Drive source is handled inside its private scope, its maps and state (keyed by its
  source id) under the mirror, and leaves only a `SYNC_FAILED` code when it fails.

`knowledge.source.inspect` counts a namespace source's meeting and chat documents by
their map's precision (`time_precision_counts`: `turn`, `marker`, `section`, and
`pending` for no map) and answers each listed document's `time_precision` and
`item_time`; a mirrored source answers no counts, and its listed titles' precision comes
from their maps read in its private scope.

## Reads

`knowledge.get` answers `discussion` for a meeting or chat document: its kind, title,
topic, item time, recording link and files, precision and participants. With
`include_turns: true` it adds a page of 200 turns and `next_turns_cursor`; the cursor is
bound to the revision, so a cursor sent after the document was written again is refused
(`CURSOR_FILTERS_CHANGED`). The read refuses `include_turns` or `turns_cursor` with
`known_as_of` or `revision` (`PAST_TIME_UNSUPPORTED`: turns are read as the document is
now), with `lines` (turn ranges count the whole text), and `turns_cursor` without
`include_turns`. A stale cursor is refused once the row is read, before the turn map, a
mirrored copy's marks or the replacers are read. A read without `include_turns` reads no
turn array.

Each turn's range and each low-confidence span's count the text the read serves as
`content`, so `content[char_start:char_end]` is the turn's text as served. A default read
leaves the [hidden passages](../features/knowledge.md#hidden-text) out, each with a
separator beside it, while the map's ranges count the stored text: the read moves each
range left by what the cuts before it removed and shrinks it by a cut inside it
(`hidden_text.ranges_in_served`), and a turn or span that cuts leave out whole is not
served, as its text is not. The cursor still counts the map's turns, so such a page lists
fewer than 200. A person's read with `include_hidden` serves the stored text and the map's
ranges as they are.

A map read that fails fails a read with `include_turns`: an answer without turns would
read as a meeting that has none. A read without it is served without `discussion`, as a
failed marks read is served without marks, and `degraded` names `discussion_unread`.

Participant emails go to the namespace's admins only (`authz.row_reach` with the admin
role); anyone else, and every read narrowed to an audience, reads `null`. Each participant
that holds person keys carries `person`, the person address its reader gets for it: the
oldest person record that reader can read among those holding the participant's keys, or
one key those records hold, `null` when there is none or more than 64 of them, a shared
identity
([one person address per reader](entity-identity.md#one-person-address-per-reader)).
Only keyed participants are looked up, at most 500 a call, so a map written before
identities were stamped makes no lookup, and neither does a read whose `fields` leave the
discussion out. A read that makes one is priced as the `persons` shape, with or without
turns, since the lookup's statements outweigh the map read; one with `fresh` stays priced
as `fresh`, and one with `links` is priced as the larger of `persons` and its links shape.
A call of several documents looks up each item's participants in that item's read, since
each answer is fitted to the reply budget with them, reads each person key's holders once
for the whole call, and is priced as `items_persons` when any item looked some up. A failed
lookup serves every `person` as `null` and `degraded` names `person_unread`, as a failed
drafts read names `drafts_unread`: the discussion, its turns and the other participant
fields are served either way. The Python SDK's `knowledge.get(include_turns=True)`,
`loom docs cat --turns` and the Documents page's turn list read the same op.

## Hits

Every read that serves a chunk, a passage or a quote's place answers `discussion` on it
for a meeting or chat, `null` for any other document: `knowledge.search` (past-time
search too), `knowledge.synthesize`'s `cited_chunks`, `knowledge.citations.check`'s
`found` answers, `search.query`'s knowledge hits and `context.pack`'s `discussion` list
(`server/knowledge/app/discussion_hits.py`, `attach_discussion`). It holds the
document's fields as `knowledge.get` serves them without participants, and the turns
the cited text covers: the first and last, or every one up to 20 with `include_turns`
(or the sentence window's with `narrow_spans`), `turn_count`, every speaker among them
in the order they first speak (`speakers`) and where the first starts (`offset_text`).
`tests/unit/test_discussion_reach.py` walks the op registry and fails when an op serves
a chunk without the field. A hit's `alternates` carry none: each names, by its address,
a passage folded into the hit and serves no text, and the hit's own `discussion` places
the text it serves.

A cited text is placed by where it stands in its document's text:

- A search hit by its chunk's recorded start (`char_start`, kept only with a section
  path; a chunk without one names no turn), and a narrowed hit by its sentence window.
  Its turns' ranges count code points of the hit's `content`, clipped to it.
- A synthesized answer's cited chunk by its chunk's start and end, read from the
  document's chunks. Its ranges count the document's stored text, which `knowledge.get`
  serves as `content` while it leaves no hidden passage out before them: the answer reads
  no document text to place the cuts.
- A found quote by its place in the raw text. The check compares a canonical form
  (`compared_text`), so `discussion.raw_index` maps a place in that form back to whole
  words of the raw text, one index per document whatever the number of quotes; a text
  whose words do not fold to the compared form maps nowhere, and a quote checked in a
  text with a hidden passage left out is not placed: its answer carries the meeting's or
  chat's fields with no turn. Its ranges count the document's text.

The map is read by the revision the cited text was read as, in one keyed read of every
cited revision on the page (at most one granule of each column per revision: about 32
MB uncompressed for 50 hour-long meetings, `test_discussion_turns_read_cost.py`). The
read has the consistency of the search that found the hits: a replica behind a revision
just written serves its hit at `section` precision. `synthesize`, which reads no
document fields, reads the kind, title, link and date from the documents' rows first,
one keyed read with no text; `context.pack` takes them from the rows its passages'
marks are read from (`hit_marks.mark_passages`), so its passages read their documents
once. A map read that fails fails the request, and in a pack the knowledge section,
which the pack leaves out and notes as `knowledge_dropped`: an answer without its
speakers would misstate who said the text. A failed document read in a pack serves its
passages' code and sources as unknown and names no speaker; a failed marks or rules
read keeps the rows, so its passages still name their speakers. A search hit with no
link takes its document's recording link.

A recording source's link is served only while the source's `recording_links` switch is
on (`discussion_hits.links_allowed`): a read whose page holds a stored link of a
recording source's document reads, per namespace, the live sources and their controls
once, and serves the link when a live recording source of that name has a controls row
of its own `source_id` with the switch on. Anything else serves no link: no row, a row
left by a removed source whose name was added again, a failed read (noted
`recording_links_unread`). Turning the switch off therefore stops the link on the next
read; the next sync pass then blanks the stored links (`_links_off_leg`, in batches of
500 before the store is opened), and with the switch on a pass adds the link to the
maps written without one, 20 instances a pass. A link of an upload is served as stored.

Agent text carries the turns as bracket labels after `date=` (the day the first cited
turn was said): ` speaker=` (the cited speakers, three at most), ` at=` (the UTC time the
first cited turn starts), ` offset=` (where it starts in the recording, `N/m:ss` in file
N of several) and ` link=` (the recording, a chat's first cited message, else the
document's link), each left out when unknown. Names pass through `label_part`, so a
name's own comma does not split the list. The legend explains each label in its own part
(`served_label.LEGEND_PARTS`), printed only with a line that carries the label.
`loom_search` prints the same labels after the hit's address, `date=` first, and leaves
out a `link=` that is the source link the line already prints.

## People's names and speaker keys

`normalize_name` is the one normalizer of a person's name: NFKC, case-folded, every run
of whitespace one space, the ends trimmed. Speaker refs and `name:` keys use it.

A **speaker key** names one person in one form: `email:` or `slack_id:` and the value
trimmed and lower-cased, or `name:` and the normalized name; an empty value has no key.
A map's `speaker_keys` are the distinct, sorted keys of its participants (name, email
and, in a Slack thread or channel-day, the Slack id) and of its turns' labels, so a
participant match is one bloom-served `hasAny(speaker_keys, ...)`. Only a Slack item's
store ids are Slack ids (`TurnMap.slack_keyed`): an issue thread's are its tracker's,
which key nothing, and a speaker erasure matches them only by email or name.

## Erasure and retention

The table holds speaker names and participant emails, so the erasure census counts it:
a namespace erasure deletes its rows (`discussion_turns.delete`), and a user erasure
deletes every key holding a row of the user, whole (`discussion_turns.delete_by_user`),
both as lightweight deletes. `knowledge_retired_purge` deletes the maps of revisions an
imported document no longer serves, before their chunks: every revision below the one
its document row holds, and that one too when the row is a delete past the restore
window. It judges them on the row its own read found, so a revision written since, or
a deleted one that can still be restored, keeps its map.

A chunk's speakers line holds only the labels its text already shows, never an email. A
speaker erasure rewrites the document with a map without the person, so no window of the
version it writes names them, and the versions below it are purged with their chunks.

## Rolling upgrade

Nothing is gated but a participant's keys (below): a build that predates the table writes
and reads no map, and its documents read `section` until the [backfill](#backfill) of a
newer build maps them, or a sync writes them again ([rule 301](rolling-upgrades.md)). The
backfill runs only on a newer leader and writes only maps and its own state rows, which
the older build does not read. A build that predates hit turns names `include_turns` in
`ignored_args` (the SDKs raise `NotAppliedError`) and serves no `discussion` on hits and
no turn labels. A build that does not keep turn authors writes no `turn_author_kind`,
which reads as unknown, and ignores a participant's `non_human`; it also renders a Slack
message's text alone, so while it runs Slack turns beside a newer build, a channel-day
whose attachments or blocks add a line is written again by each in turn
([rule 511](rolling-upgrades.md#the-rules)). A build that predates person identities
ignores a participant's `email_verified` and `person_keys` and writes the column's default
`[]`, so no writer stamps a participant's keys until every live replica runs migration 395
([rule 779](rolling-upgrades.md#the-rules)). Readers know the `issue_thread` and
`email_thread` item types before any source writes one, so a build that predates them
never meets an issue or email thread's map.
