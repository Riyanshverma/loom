# Chat app

The chat app (`chat_app/`, the `loom-chat-app` package) turns questions posted on a chat
platform into answers from Loom's assistant. It answers direct messages and mentions,
asking Loom acting for the person who sent each one under the audience of the
conversation, and posts an answer only once Loom verified it. A direct message that is
one command word gets the app's own reply, and a person's Home lists the sources they
can search, each with no model call.
Before any Loom call it checks the conversation, the person and its limits, and a turn
it cannot confirm gets the app's own sentence instead. It runs apart from the server,
reaches Loom only through the Python SDK, and keeps its own store of turns. This page
explains how a chat event becomes a turn, what the app checks before it asks, how
replicas share the turns, what the app posts and what the store holds. Its
configuration and commands are in the [README](../../chat_app/README.md), and running it
in [chat app operations](../operations/chat-app.md).

## Source entry points

- `chat_app/loom_chat_app/intake.py` (`take`, `run`): skips the events that ask nothing,
  stores the turn, then acknowledges the event; a Stop, a Home open and a new
  conversation go to their handlers once acknowledged, and any other click or a dialog
  sent to the answer's buttons.
- `chat_app/loom_chat_app/admission.py` (`admit`, `ConversationCache`): whether the app
  answers in the conversation.
- `chat_app/loom_chat_app/audience.py` (`resolve`, `echo_ok`, `withheld_note_due`,
  `Directory`, `MembershipCheck`, `GroupCheck`, `MapCheck`): whom an answer is read for
  and where it goes. `chat_app/loom_chat_app/alerts.py` (`owner_alert`, `settle`): the
  owner alerts.
- `chat_app/loom_chat_app/identity.py` (`decide`, `confirm_grant`): who a question is
  asked for, and Loom's confirmation that it acts for them.
- `chat_app/loom_chat_app/limits.py` (`Slots`, `MAX_MESSAGE_CHARS`, `MAX_HISTORY`): the
  answer slots, the longest question and the most history a follow-up sends; the store
  holds the limits replicas share (`Store.per_person`, `Store.requeue_kept`,
  `Store.expire_queued`).
- `chat_app/loom_chat_app/threads.py` (`history`, `dm_capped`, `session_title`,
  `late_line`, `delivery_header`, `ref_text`, `attachment_text`): the one plain
  rendering of a message, the labelled history a follow-up sends, and the lines a
  question's thread adds to its answer.
- `chat_app/loom_chat_app/ttl_cache.py` (`TtlCache`): the checks' per-process cache.
- `chat_app/loom_chat_app/store/base.py` (`turn_id`, `NewTurn`, `Turn`, `Store`): the
  store protocol. `store/postgres.py` (`PostgresStore`) and `store/embedded.py`
  (`EmbeddedStore`) implement it; `store/migrations/<backend>/NNN_*.sql` hold the tables.
- `chat_app/loom_chat_app/scheduler.py` (`Scheduler`): the two pickers, lease renewal,
  the reaper, the clear of the signals ended turns left, the expiry of turns that waited
  too long for a slot, the poll for Stops asked on other replicas, the retention sweep,
  the gauges and the drain.
- `chat_app/loom_chat_app/progress.py` (`Progress.begin`, `Progress.show`,
  `Progress.settle`, `Progress.settle_leftovers`, `Progress.on_stop`,
  `Progress.poll_stops`): what a turn shows its asker while it is answered, the clear of
  it on every exit, and Stop.
- `chat_app/loom_chat_app/lifecycle.py` (`Runner.run_turn`, `Runner._checks`,
  `Runner.post`, `Runner.post_parts`, `Runner.finish`, `Runner.expire`,
  `Runner.maintain`): one pass of one turn.
- `chat_app/loom_chat_app/commands.py` (`match`, `run`, `status_state`): the commands a
  direct message runs with no model call. `chat_app/loom_chat_app/catalog.py`
  (`Catalog.view`, `Catalog.sources_vars`, `first_sentence`): each person's catalogue
  view, kept per process. `chat_app/loom_chat_app/home.py` (`Home.home_opened`,
  `Home.conversation_started`): a person's Home and the welcome of a new conversation.
- `chat_app/loom_chat_app/inventory.py` (`load`, `ids`, `document`, `text`, `render`,
  `render_parts`, `preview`) and `chat_app/loom_chat_app/messages.yaml`: the message
  inventory.
- `chat_app/loom_chat_app/sources.py` (`number`, `statements`, `source_lines`,
  `support_blocks`, `owner_line`, `attachments_note`, `cost_footer`): the answer's
  citation markers as numbers, its statements, a line per source and the lines under it.
  `chat_app/loom_chat_app/coverage_words.py`, written by
  `scripts/codegen/coverage_words.py` from the server's coverage vocabulary: the words
  of the not-searched lines.
- `chat_app/loom_chat_app/renderer/ir.py` (`Document`, the blocks, `Payload`,
  `Rendered`): the neutral form of a message and the sealed payload every post takes.
  `renderer/compose.py` (`answer_document`) builds an answer's blocks,
  `renderer/markdown.py` (`parse`) reads its Markdown with every link vetted, and
  `renderer/split.py` (`Limits`, `parts`) splits the blocks into messages the platform
  takes.
- `chat_app/loom_chat_app/loom_client.py` (`LoomClient.answer`, `classify`): the
  question to the assistant's chat route, with the turn id as its turn key and the
  turn's request id. It yields the answer's events, `LoomEvent` (`Step`, `TextRetry` or
  `Final`); `Final` holds the whole answer, its charts included, the only input a post
  is built from. `classify` decides what a turn does after Loom refused or failed it.
  `whoami` and `call` are the checks the app makes before it asks.
- `chat_app/loom_chat_app/charts.py` (`check_spec`, `layout`, `render_png`, `alt_text`,
  `rows_table`, `post_charts`, `dropped_lines`): an answer's charts as images, or as
  their rows. `chat_app/loom_chat_app/feedback.py` (`actions_for`, `Feedback`): the
  answer's buttons, a vote recorded in Loom and Delete.
- `chat_app/loom_chat_app/config.py` (`load`, `unmapped_service_problem`): the config
  file's static checks, and what Loom's answers must say before the app answers an
  unmapped person as itself.
- `chat_app/loom_chat_app/readiness.py` (`Readiness`, `State`, `CHECKS`): the named
  readiness checks, run every interval, and the status file the probes read.
- `chat_app/loom_chat_app/delegation.py` (`person_grants`, `StoreGrants`, `sign_state`,
  `open_state`): a person's delegation grant and PKCE verifier in the store, loaded
  before and written back after one call of the SDK's `DelegationClient`, and the signed
  state a consent link carries. `chat_app/loom_chat_app/callback.py` (`app`,
  `CallbackServer`): the consent callback, the one route the app serves.
- `chat_app/loom_chat_app/adapters/` (`base.Adapter`, `load`, `register`, `names`,
  `renderer`): the platform protocol and the adapter registry. `testing.MemoryPlatform`
  is the in-memory platform the tests run on; `slack/` is the adapter for the first chat
  platform, with `slack/text.py` (`render`, `plain`) writing its message syntax as the
  plain rendering.
- `chat_app/loom_chat_app/app.py` (`live_checks`, `main`): the checks only Loom can
  answer, then one replica, until a stop signal or an error that ends intake.
- `chat_app/loom_chat_app/cli.py`: `chat-app serve`, `chat-app check-config`,
  `chat-app replay`, `chat-app forget` and `chat-app preview`.
- `chat_app/Dockerfile` and `chat_app/chart/`: the image and its Kubernetes chart, with
  the alert rules in `chart/rules/`.

## Turns

A turn is one chat message the app answers. Its id is the SHA-256 of the platform,
workspace, conversation and message key. The event kind is not part of it, so a post
delivered both as a mention and as a direct message is one turn, and a redelivered event
finds the turn it already started (`INSERT … ON CONFLICT DO NOTHING`).

Intake commits the turn row first and acknowledges the event after it. When the store
cannot be reached, the event is not acknowledged and the platform delivers it again; the
turn id absorbs the redelivery. Acknowledging first would lose the question when the
write fails.

An event starts no turn, and is acknowledged at once, when it is not a mention, a direct
message or a follow-up in a thread, when a bot posted it that `identity.automations`
does not list, or when it is a system message. An edit in a direct conversation with the
app starts a turn when it adds the app's mention within `ui.edit_window_s` of the
message; the turn is the message's own, so a message that already has a turn gets no
second one. The adapter delivers edits only from direct conversations, so an edit
elsewhere asks nothing. A listed bot's post is an `automation`
turn. The adapter maps its platform's message subtypes to neutral ones: `""` for a plain
message, `file` for one with a file and `broadcast_reply` for a thread reply also sent to
the conversation. Any other subtype is a system message.

Every turn row carries the adapter's name as its platform, the name `chat-app forget`
deletes by: an event that names another platform is logged as `event_refused` and
acknowledged without a turn, and a replica refuses to start an adapter that names itself
other than `platform.adapter`.

The app answers in a direct conversation with it, and where it is mentioned in a
channel. An answer in a channel is read under an audience no wider than the people who
read it, or goes to the asker alone (see
[Audiences and delivery](#audiences-and-delivery)).

## Lifecycle

| State      | Entered when                                                                                                                                                                                                          | Next                           |
| ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ |
| `stored`   | intake stores the event; the reaper returns a turn whose lease lapsed; a retryable failure; Loom answers that another request with the same turn key is running; `chat-app replay`                                    | `running` (admission pass)     |
| `admitted` | the admission pass ends; Loom had no room for the answer and the turn's wait allows a retry; a drain cancels an answering pass                                                                                        | `running` (answering pass)     |
| `running`  | a pick leases the turn                                                                                                                                                                                                | any other state                |
| `posted`   | the answer or a command's reply is posted, an answer an earlier attempt posted is found, or the asker stopped the answer                                                                                              | removed by the retention sweep |
| `failed`   | a check refuses the conversation, the person or the question; a limit refuses it; the question was deleted; Loom or the platform refuses for good; Loom's answer is empty, or was not read for the audience asked for | removed by the retention sweep |
| `dead`     | a counted attempt fails, or a lease lapses, at `store.max_attempts`                                                                                                                                                   | `stored` by `chat-app replay`  |

A turn runs in two leased passes:

- **Admission pass.** `pick_stored` leases the oldest due `stored` turn, with no order
  rule. The pass runs the turn's checks (see [Checks before Loom](#checks-before-loom))
  and never asks the assistant or posts an answer, except a command's reply
  ([Commands without a model call](#commands-without-a-model-call)). `mark_admitted`
  then returns the turn to `admitted`, and the pass is not counted as an attempt.
- **Answering pass.** `pick` leases the oldest due `admitted` turn that no earlier open
  turn of the same requester in the same thread holds back. The pass runs the checks
  again, asks Loom for the asker, posts the answer and settles the turn `posted`.

Each replica runs up to `limits.inflight_per_replica` admission passes at once, and as
many answering passes, each under one of its answer slots (see [Limits](#limits)).
After a retryable failure the next attempt waits `5 × 2^(attempts − 1)` seconds, at most
60; after Loom answers that the turn's answer is still running, it waits
`store.lease_ttl_s`. A Loom failure is retried when no answer came or the response broke
off before its end (a status-0 `dependency` error, which the SDK does not resend; the
turn key makes a resend safe), and while the token file has held no usable token
(`NO_TOKEN`); [failures](#failures) lists the rest. Any other status-0 error is not
retried: a refusal of the app's own credential, or of a request the SDK will not send,
settles the turn `failed` at once, as a 401 does. A token the SDK refuses, such as one
with a line break inside, counts as no token: the app keeps the token it has and logs
`token_refused` once for that version of the file.

The first attempt of a turn sets its request id, `chat-` and 24 hex characters, in the
turn row (`set_request_id`, which keeps an id already set). Every Loom call, note and
settle of the turn uses it, across attempts, so Loom's ledger row of the answer is
found by the id the turn's notes show.

## Checks before Loom

`Runner._checks` runs in both passes, after the resume check and before any answer is
asked for. A check that refuses posts the entry named below and settles the turn
`failed`; nothing is asked of Loom. In order:

1. **Conversation** (`admission.admit`). The conversation is looked up; a failed lookup
   refuses with `check_failed` (reason `conversation_lookup`): an unchecked conversation
   is never admitted. It logs a `conversation_lookup_failed` warning with the platform's
   error code, such as `missing_scope` for an app installed without a scope the build
   uses. A direct conversation of several people refuses with `group_dm`.
   One shared with, or pending to, another organisation refuses with
   `shared_conversation` (reason `external`). The lookup reads no member of the
   conversation.
2. **Person** (`identity.decide`, see [Asking for the person](#asking-for-the-person)). A
   bot the config does not list settles `skipped` with no post; a deactivated person
   refuses with `revoked`, a guest of the workspace with `guest_refused`, and a person
   the app cannot map, under `identity.unmapped: refuse`, with `unmapped`.
3. **Readiness** (`Runner._ready`). While the replica is not ready (see
   [Readiness and deployment](#readiness-and-deployment)) the turn refuses with
   `unavailable` (outcome `error`), its reason the first failing check, and logs
   `not_ready_refusal`. It comes before the question's read, which in a channel needs a
   history scope, so an app not yet installed again from a manifest that adds one still
   tells the asker. The admission pass has not yet resolved where the answer goes, so
   outside a direct conversation the asker alone sees its note in the question's thread;
   the answering pass posts it where the admission pass said.
4. **Question.** The question is read from the platform again; a deleted one settles
   `skipped` with the reason `question_gone` and no post. One with no text once the
   app's own mention is removed, such as a mention alone, refuses with `question_empty`
   (outcome `refused`). One over 20,000 characters refuses with `question_too_long`
   (outcome `too_long`).
5. **Questions per person**, in every admission pass (see [Limits](#limits)).
6. **Audience** (`Runner._resolve`, see
   [Audiences and delivery](#audiences-and-delivery)).
   The members of a public conversation, or of a private one whose answer may go
   elsewhere than to the asker alone, are read (`audience.reads_members`); a failed
   read, a read that lists no reader (`no_readers`; the asker is one), or a membership
   check the platform did not answer, refuses with `check_failed` (reason
   `conversation_lookup`). An automation whose answer would go to the asker alone
   settles `skipped` with the reason `automation_restricted` and no post: a bot cannot
   be sent a direct message. The admission pass records where the answer goes; an
   answering pass that finds it would go elsewhere, because a fact changed between the
   passes, posts `unavailable` where the admission pass said and settles `failed` with
   the reason `audience_changed`.
7. **Grant**, for a mapped person under `identity.required_grant` (`identity.confirm_grant`).

The Loom calls among the checks are a mapped private conversation's membership check
(`identity.members_in`) and the grant's `/v1/whoami`, after every platform check. What a
lookup answered is cached per process, at most 10,000 entries each: a conversation for
600 seconds, a person (in the adapter) for 600, a confirmed grant for 600, and a
conversation's members and its membership check for `audience.membership_cache_s`. A
failed lookup and a refused grant are never cached, so they are read again. So the
answering pass repeats the checks with no new call in the common case, and refuses with
the same entry when a fact changed between the passes. A refusal the asker reads
privately goes to them alone in any conversation but a direct one (see
[Messages](#messages)).

## Audiences and delivery

An answer posted in a conversation is read by everyone in it, so it may cite only what
they all may read. The app sends each question with an audience (`loom.audience`), and
Loom reads the answer for the asker and the audience both
([audience-scoped retrieval](../guides/audience-scoped-retrieval.md)). An answer read
under the asker's reach alone goes where only the asker reads it. `audience.resolve`
picks the audience and the delivery by the first rule that holds:

| Conversation                                                               | Audience                                                | Delivery                               |
| -------------------------------------------------------------------------- | ------------------------------------------------------- | -------------------------------------- |
| a direct conversation with the app                                         | none: the asker's own reach                             | `thread`                               |
| any other with a guest of the workspace among its members                  | none                                                    | `asker`                                |
| a public channel                                                           | `audience.workspace`                                    | `thread`                               |
| a private channel `audience.map` lists, whose members are all in its group | the group                                               | `thread`                               |
| any other private channel                                                  | `audience.private`: `asker` sends it to the asker alone | `asker`, or `thread` under an audience |

An audience the config names is `everyone`, `public` or `group:<id>`. The config refuses
`user:<person>` (`audience_names_person`): Loom would read the answer for what the asker
and that person both read, while every member of the conversation reads it.

**Membership.** For a private channel the map lists, `MembershipCheck` reads who the
conversation's members are afresh, leaves out bots and deactivated accounts as the
directory serves them (`audience.readers`, which the guest rule reads too: neither reads
an answer), and asks Loom with the bot's own token whether every one, by verified email,
is in the group (`identity.members_in`, at most 500 a call). The result is kept
`audience.membership_cache_s`, so a member who joins or leaves counts within that time;
a member's flags may be as old as the directory (see below). The members it reads are
kept as the turn's read of them for guests finds them, so a check reads them once. The
bot must be registered for the group (`loom bot create --audience-groups`). A guest
among the members, a member with no verified email, one outside the group, a
conversation found public, or a check Loom did not answer sends the conversation to the
next rule; a check the platform did not answer, or answered with no reader
(`no_readers`; the asker is one), refuses the turn, as a failed read of the members
does, and a failed check is never kept. The check is made again, past what is kept,
just before the answer is posted ([before the post](#before-the-post)). A map entry for a
public conversation is never used: anyone may join it. The turn counts
`audience_map_fallback` when a listed conversation is answered under another rule.

**Groups.** A group `audience.workspace` or `audience.private` names should hold every
full member of the workspace. Every `audience.group_check_s`, one replica, the holder of
the period's lease in `chat_app_meta`, reads the platform's directory and counts the
full members (no guest, bot, deactivated or external account) outside the group, halving
each list Loom finds someone outside, up to 50; a member with no verified email counts
as outside. It asks about a list's first half, and about the second only when the first
holds someone too, so each outside person costs 9 to 18 calls. After its first 20 calls
the count makes one every 3 seconds, a third of Loom's default limit of 60 membership
checks a minute per caller, so the turns' membership checks keep the rest. It renews its
lease once the directory is read and at each paced call; a count whose lease another
replica took meanwhile stores nothing, its failure included. A count that fails, the
directory's read included, stores its reason beside the last count and drops its lease,
so the next pass of any replica counts again; a directory past the adapter's bound
(`too_many_people`) keeps the lease, so it is read again a period later. Each group's
count runs apart from the map's read and from the other groups', so a long map read
never delays a count. Every replica reads the stored count at each readiness pass. A
count is used for two periods, as long as the directory serves a person for. Past that
it is used only while the next count runs, its lease renewed, and no count failed since;
otherwise the group is unchecked (`count_overdue` when no count failed). While a group
has someone outside, or is unchecked, a public conversation is read under `everyone`
instead, unless `audience.public_while_incomplete` is `keep`, and a private one goes to
the asker alone.

**The directory** (`Directory`) holds the workspace's people for a replica's turns and
its counts. Each readiness pass starts its read once it is `audience.group_check_s` old,
the first before the replica serves, and a count that finds it that old waits for the
read and fails when it fails. A read that fails, or lists no one (`no_people`), is tried
again a minute later, or a period later past the adapter's bound (`too_many_people`). A
person is served as the last read found them while it is under two periods old, so a
person's guest, deactivated and email flags may be that old. A person it does not hold
is looked up alone, eight at a time, as the adapter keeps them (600 seconds). A turn
with more than eight to look up because the directory was never read, or is two periods
old, first waits up to 30 seconds for the read in flight, and a read that lands between
its lookups serves the rest. With no read landed, a turn with more than 32 to look up
fails `directory_unread` and refuses with `check_failed`: each lookup spends the
platform budget every turn's check of its asker needs.

**Delivery to the asker.** The answer goes to the asker's direct conversation with the
app (`Target.dm`), and the turn records where it landed (`dm_conversation`,
`dm_message_key`) so a resumed turn finds it there. The asker alone sees
`delivered_pointer` in the question's thread. A note that takes the answer's place, such
as `unavailable`, goes the same way. The pointer, and the withheld note beside an
answer, follow a post that landed: one the platform refuses, as when the asker left the
conversation meanwhile, is logged (`pointer_failed`, `withheld_note_failed`), and the
turn settles from what landed. The answer starts with `dm_header`: the question on one
line, cut to 300 characters, and a link to it labelled `dm_header_link`
(`Adapter.permalink`). A reply under that answer in the direct conversation is a
follow-up: `Store.turn_by_dm` finds the turn it answered, and the follow-up's history
starts with that turn's question, read again where it was asked, and the answer (see
[Questions and history](#questions-and-history)).

**What Loom echoes.** The question carries `loom.namespaces` when `loom.namespaces` is
set. The answer's last event echoes the audience it was read for and the namespaces it
read. An answer whose audience differs from the one sent, or that read a namespace
outside the home namespace and `loom.namespaces`, is not posted: the turn posts
`unavailable` and settles `failed` with the reason `audience_echo`, and counts
`audience_mismatch`. A server that does not echo them, such as an older build during a
rolling upgrade, makes the SDK raise `NotAppliedError`, which ends the same way. The SDK
sends the audience in the `X-Loom-Audience` header too, so a build that refuses an
audience refuses the question as misconfigured before it reads anything, and Loom
refuses one `503 OVERLOADED` (reason `rollout_incomplete`) while any of its replicas
does not read an audience yet: the turn waits again, as for any `OVERLOADED`. The
config refuses `@me` as a namespace (`personal_namespace`): Loom reads it as each asker's
personal collection and echoes that collection's own name, so no answer that read it
would be posted.

**What the audience left out.** When the answer's coverage counts items withheld for the
audience or for a label, or a source skipped or partly searched for the audience, as
Loom marks a source fed by a namespace the audience cut, the asker alone reads
`withheld_for_audience` beside the answer: they may read more in a direct message. The
coverage counts only what the asker may read, so it never tells them of anything they
could not read.

**Owner alerts** (`alerts.owner_alert`) go in a direct message to
`identity.owner_contact`, required once an audience names a group: a map entry for a
public conversation (`owner_audience_map_public`), a group with full members outside
(`owner_audience_group_incomplete`), a group whose latest count failed, or with no count
for two periods and none running, with the reason, such as a bot not registered for it
(`owner_audience_group_unchecked`), and Loom refusing an answer as misconfigured
(`owner_loom_misconfigured`). Each cause alerts once, by a claim in `chat_app_meta`; the
claim is dropped once the cause clears (for a misconfigured refusal, once an answer is
posted), so it alerts again when it comes back. The readiness loop sends the audience
alerts in the background after each pass, so a slow or rate-limited post never delays
the readiness state. The map's public conversations are read by one replica per
`audience.group_check_s` (`MapCheck`), paced as a count's calls with its lease renewed at
each, since every turn's conversation lookup spends the same platform budget. It stores
the set, each entry with when a read last listed it, a conversation it cannot read kept
as last found. A replica reads, adds and drops only the entries its own map lists, and
one whose map lists none takes no lease. An entry counts for two periods after a read
last listed it, and past that only while the next read runs, when the latest read listed
it; a read first drops the entries no read listed for two periods, so an entry that left
every config is named public from what was last found for two periods at most.
Every replica alerts from that stored set, less the entries its own map does not list,
and from the stored group counts, so replicas never disagree on a cause. A replica drops
only the claims of the map entries and groups its own config names: during a rolling
change of config, a replica without an entry leaves the entry and its claim to the
replicas that still list it, and drops the claim once it is a day old, so an entry added
back after it left every config alerts again.
A group's `owner_audience_group_incomplete` claim stands while the group is unchecked:
only a count that finds no one outside clears it. A post that fails, or is cancelled as
the loop stops, drops its claim, so the next pass tries again.

### Before the post

Just before an answer goes to a conversation's thread, after its echo was checked, the
answering pass reads the conversation again past every cache: the conversation, its
members and a mapped conversation's membership check, each kept in place of what was
(`Runner._destination_holds`). The membership check takes the conversation's kind from
that lookup instead of looking it up again. The answer is posted in the thread only when the
conversation still takes its answers there and the audience Loom echoed covers the one
it now resolves to (`audience.covers`): an answer read for `public` goes anywhere, one
read for `everyone` to a conversation read under a group, and any other only where the
same audience reads. Otherwise, or when a read fails or admission now refuses the
conversation, the answer goes to the asker
([delivery to the asker](#audiences-and-delivery)), the turn records that delivery and
settles `posted` with the reason `destination_changed`, and
`loom.chat_app.destination_changed` counts it. An automation's turn settles `skipped`
with the reason `automation_restricted` and no post instead: a bot cannot be sent a
direct message. A direct conversation is not read again, and the answer goes to that one
resolved place, whatever its text names. Loom applies the same bound on its side: a tool
result holding an item the answer's audience may not read never reaches its model
([sinks for shared destinations](security.md#sinks-for-shared-destinations)).

Each answer posted in a thread pays for the check in platform calls: one conversation
lookup and, where the conversation's rules read its members (`audience.reads_members`),
one listing of them, paged for a large conversation, with a lookup of each member the
directory does not hold. A public conversation read for its guests is listed on every
answer. These calls spend the same platform budget as the turns' own lookups, and a call
the platform refuses for its rate sends the answer to the asker as any failed read does.

## Order

A requester's questions in one thread are answered in the order they were posted. The
adapter sets `thread_key` for each message:

- the thread root's key for a message in a thread;
- the message's own key for a top-level message in a channel, so a follow-up in its
  thread shares the key;
- `''` for a top-level message in a direct conversation, so the whole conversation is
  one ordering scope.

`pick` skips a turn while an open (`stored`, `admitted` or `running`) turn of the same
platform, workspace, conversation, `thread_key` and requester has a smaller
`(posted_at, turn_id)`. `posted_at` is the platform's message time, so a redelivered
earlier message, written after a later one, still runs first. Two requesters in one
thread do not wait for each other.

Two replicas cannot break the order. A turn one replica has leased stays `running`, so
every other replica's pick still skips the requester's later turns, and each pick takes
its row with `FOR UPDATE SKIP LOCKED`, so replicas never wait on each other.

A turn waiting behind the requester's earlier turn has not begun to wait for a slot:
when a turn ends (settled, or moved to `dead`), the store sets `queued_since` to the end
time on the requester's later open turns in the thread. A pick and `mark_admitted` keep
`queued_since`, a retry or a lapsed lease sets it to the turn's next attempt time, and
settling clears it.

The admission pass has no order rule, so it reaches a turn while the requester's earlier
one is still open. It posts `queued_note` in the question's thread, or to the asker alone
under delivery to the asker, and counts `queued_notes`; the turn is answered once the
earlier one ends, and never gets `busy` for that wait.

## Questions and history

The store holds no message text, so the answering pass reads the question again and, for
a reply in a thread, the whole thread (`Adapter.thread`, oldest first, at most 2,000
messages), and keeps them in memory for the one request. Of the thread's messages, only
those the history may send carry their text: the app's own and the newest
`threads.history_messages` others' before the question, so no name is looked up for the
rest. Each adapter writes a message in one plain rendering (`threads`): a conversation
reference as `#name (id C1)`, a mention as the person's display name, a link as
`label (url)`, an attachment as `[attachment: name]` on its own line, and the app's own
mention removed. A reference with no label is named for a public conversation only: the
platform shows any other to people outside it without its name, so it reads as
`#(id C1)`. A name is display text the model reads, never identity, and a lookup that
fails keeps the label the message carries or a neutral word. The app's own answer reads
as its text, without its header, and then its sources as `Sources: <title>; <title>`.

A follow-up sends the newest `threads.history_messages` messages of its thread before
the question (at most 50, the most Loom takes), each cut to 20,000 characters and
labelled with its `speaker`: `asker`, another `person`, a `bot`, or the app's
`assistant` answer, and the author's `name`. The app's progress messages, notes,
pointers and `Stopped.` are left out. Loom fits the history to its budget and dates it,
and its answer's `history_used` (read, left out, cut) is logged as counts. A server
that does not read the labels answers with the roles alone. A thread read that stopped
at 2,000 messages before the question holds the thread's start rather than what was
said just before it, so none of it is sent, and the `history` log line says
`truncated`.

In a thread of a direct conversation, a question past `threads.dm_message_cap` human
messages gets `dm_cap` in place of an answer, with no Loom call, and settles `posted`
with the outcome `dm_cap`.

A new session's title is the question's first 60 characters on one line, set with the
session status and no model call; the platform keeps the first question's. An answer
posted more than `ui.late_reply_after_s` after its question starts with a line saying
how many messages anyone but the app posted since where it was asked
(`late_reply`, `late_reply_one`, or `late_reply_many` past 100). An edit asks when it
arrives, so the line measures from the time intake stored the edit's turn and counts the
messages posted after it.

## Leases, the reaper and the fence

- A pick sets `lease_until` to `store.lease_ttl_s` from now and counts an attempt.
- Every `lease_ttl_s / 3` the replica renews the leases of the turns it runs.
- Every `lease_ttl_s / 3`, with up to 20% jitter, the reaper returns `running` turns
  whose lease lapsed to `stored`, or to `dead` at `store.max_attempts`.
- Before every post, `fence` keeps the lease, or takes back a lapsed lease no other
  replica took. When another replica holds a live lease, the post is not made and the
  turn counts `lease_lost`. A turn posts only through `Runner.post` and, for an answer's
  messages, `Runner.post_parts`, and each fences before every message, so no post skips
  the fence: a slow replica still delivers its answer, and a replica whose turn was
  taken over posts nothing.

## Resume and the turn key

Every post carries the metadata `{type: "loom_answer", run_id, turn_id, part}`, with
`part` `answer` for the answer, `progress` for the progress message, `stopped` for
`Stopped.` and `note` for any other sentence, and is recorded in the turn's
`marks.posted`, except the progress message, which `marks.open` records (see
[Progress and Stop](#progress-and-stop)). Each message of an answer also carries `seq`,
`k/n` for the k-th of its n messages, and is recorded as it lands, so a kill between two
of them leaves a record of the ones posted.

A turn picked with more than one attempt, handed back by a drain, or sent back by
`chat-app replay` (reason `replayed`, its attempts reset) first looks for an answer an
earlier attempt posted before it could settle. An answer whose every message is in the
turn's `marks.posted` settles it; else it asks the platform for the answer posts of the
turn at the answer target (`Runner.answer_target`, `Adapter.find_post`, posts whose
`part` is `answer` only), which finds an answer posted just before a kill: the
question's thread, or under `asker` delivery the direct conversation the answer went to,
read at its top. When every message of the answer exists, the turn settles `posted` with
the reason `found_post`, records the posts, and asks Loom nothing; an answer post with
no `seq`, from a build that posts an answer as one message, is a whole answer. When only
some exist, a lost lease stopped the posting part-way and Loom has completed the answer,
so asking again would be refused: the turn posts `lost_answer` as a note in place of the
answer, with the pointer under `asker` delivery, and settles `failed` with the outcome
`error` and the reason `lost_answer`, asking Loom nothing. During a rolling upgrade, a
build that posts an answer as one message takes any answer post as the whole answer: a
turn it resumes after a newer build posted only some messages settles `posted` with
`found_post`, and the asker keeps those messages with no `lost_answer` note. This runs
before the other checks, in either pass. The conversation's kind comes through the
admission cache, and no thread of another kind is read. When the lookup fails, as it can
right after a deploy, while the cache is empty and the platform limits calls, only a
direct message's thread is read, since it comes only from a conversation of the asker
and the app; a channel's turn settles from its record alone. The asker's direct
conversation is always read. A note is never taken for the answer.

Each question carries the turn id as its turn key (`loom.turn_key`; see
[turn keys](assistant.md#turn-keys)), so Loom runs one answer per turn whichever replica
asks:

- `409 ANSWER_ALREADY_STARTED` with reason `running`: another request runs the answer.
  The turn goes back to `stored` with the reason `running`, the attempt counted, and
  asks again after `store.lease_ttl_s`: by then the replica that runs the answer has
  posted it, or its lease lapsed.
- `409 ANSWER_ALREADY_STARTED` with reason `completed`: the answer ended. When an answer
  post of the turn exists, the turn settles `posted`. Otherwise the app posts the
  `lost_answer` entry at the answer target, "I lost this answer while posting it; please
  ask again. Request `<id>`.", and settles `failed` with the outcome `duplicate` and the
  reason `completed`.

A cancelled turn closes its Loom stream, and Loom releases the turn key. A server that
does not read the turn key answers every request, so two replicas may both ask for one
turn; the fence still lets only the lease holder post.

## Asking for the person

The app asks Loom as a trusted caller acting for the person who asked
(`X-Loom-On-Behalf-Of`; see [delegation](delegation.md)), and Loom's ledger row of the
answer names the person as the subject and the app as the party that asked. The answer
is bounded by what that person may read only when the app's bot carries the
`acting_for: strict` flag ([bot flags](../guides/tokens-and-grants.md#bot-flags)):
without it, acting for a person is attribution, and the answer reads what the bot reads
for everyone who can message the app.

`identity.decide` maps the person to whom Loom is asked for, by the first rule that
holds:

1. A bot is asked for as the app itself, naming no person, when `identity.automations`
   lists its bot id; any other bot is skipped.
2. A person the platform deactivated is refused (`revoked`, reason `deactivated`).
3. A guest of the workspace is refused (`guest_refused`, reason `guest`).
4. A person whose email the platform confirmed, in one of `identity.email_domains`, is
   that email, case-folded. The email, trimmed, must be printable ASCII before any case
   change, since folding a non-ASCII address can spell another person's ASCII one. A
   domain entry that starts with a dot also takes its subdomains.
5. Anyone else, under `identity.unmapped: refuse` (the default), reads the `unmapped`
   entry, and the turn settles `failed` with the outcome `refused` and the reason
   `no_email` or `outside_domain`.
6. Under `identity.unmapped: service`, anyone else is asked for as the app itself, with
   `X-Loom-Unmapped-Person` naming their platform user id and no acting-for header.
   Loom honours the header only from a trusted caller acting as itself, and records it
   on the read.

A failed user lookup is retried like any retryable platform error.

Under `identity.required_grant` (the default), a question of a mapped person whose
grant is not confirmed in the cache asks `/v1/whoami` acting for them, and Loom's answer
decides:

| `/v1/whoami` answered                             | The turn                                                       |
| ------------------------------------------------- | -------------------------------------------------------------- |
| `403`                                             | `unavailable`; reason `whoami_refused`                         |
| `authenticated: false`                            | `unavailable`; reason `not_authenticated`                      |
| `impersonated_by` other than the app's subject    | `unavailable`; reason `not_trusted_caller`                     |
| `acted_for_active: false`                         | `revoked`; outcome `refused`, reason `acted_for_refused`       |
| no `holds_own_grant` (a Loom too old to send it)  | `unavailable`; reason `contract_too_old`                       |
| any other failure that asking again cannot change | `unavailable`; reason the error's code, such as `auth_invalid` |
| `holds_own_grant: null`, or a retryable failure   | back to `stored` after 30 seconds, reason `whoami`             |
| `holds_own_grant: false`                          | `no_grant`; outcome `refused`, reason `no_grant`               |
| `holds_own_grant: true`                           | confirmed and cached for 600 seconds                           |

An `unavailable` row is the app's own setup, never the person's: the turn settles with
the outcome `error`, and the app logs a `grant_check_failed` error line with the reason.
`/v1/whoami` answers `403` only for an acting-for header the app's token may not send,
such as a strict caller's delegated token, never for the person's state, which it
reports in `acted_for_active`; `authenticated: false` means Loom refused the app's own
token. A failure that is not retryable is the app's own too: Loom refused the app's
token (`401`), or the SDK refused the app's credential or the request before sending
it, as when Loom's token endpoint refuses the bot's key at sign-in. Asking again
changes none of them, so the turn settles at once instead of waiting out
`store.max_attempts`.

`impersonated_by` names the app only when Loom honours its acting-for, that is when the
app's subject is a trusted caller. `holds_own_grant` says whether the person holds a
grant of their own, not one through a group or everyone, on a namespace of the app's
token. Under the bot's `acting_for: strict` flag an answer reads only what the person's
live grants allow, so a grant revoked within the cached 600 seconds reaches nothing.
Without strict acting-for the cached confirmation holds for up to 600 seconds after the
grant is revoked. Without `required_grant` nothing is asked before the answer, and the
chat route still refuses a person Loom revoked. Nothing then checks that Loom honours
the app's acting-for: a Loom that does not list the app's subject as a trusted caller
ignores the header and runs every answer as the app itself, with the app's reach and no
person on the ledger.

Under `identity.unmapped: service`, `chat-app serve` first asks Loom whether answering
an unmapped person as the app is safe (`app.live_checks`), and refuses to start with
`unmapped_service_refused` when it is not: with the reason `audit_reads_required` while
Loom must record each read with its person (`ops.capabilities` answers
`audit_reads_required` other than `off`, or not at all), with `restricted_namespace`
while a namespace the app answers from is open neither to everyone nor to the public
(`/v1/whoami?ceiling_access=true`), at the key that names it (`loom.namespace` before
`loom.namespaces`), with `not_trusted_caller` when whoami reports no `ceiling_access`
(Loom sends it only to a trusted caller, and an older Loom not at all), and with
`unchecked` when Loom does not answer.

The app's own token is renewed `readiness.token_min_left_s` plus 60 seconds before it
ends (960 seconds at the defaults). Loom refuses an answer whose token ends sooner than
an answer may run, so renewing later would leave the token's last minutes refusing every
question. The SDK renews a token halfway through its life at the latest, so with a key the
config refuses a `token_min_left_s` above 1740, the most a bot's hour-long token keeps.

## Limits

A limit makes a turn wait, wait again, or end with the app's own sentence; none answers
past it.

- **Answer slots.** A replica holds at most `limits.inflight_per_replica` answers at
  once (`limits.Slots`). The answer picker takes a slot before it leases a turn and
  frees it when the pass ends, so a replica whose slots are all held leases nothing, and
  the turn waits in the store for any replica with a free one. The admission picker
  takes no slot: a turn's checks and refusals reach the asker while every slot is held.
- **Wait for a slot.** Every 5 seconds each replica takes the turns whose wait for a
  slot (`queued_since`) passed `limits.queue_wait_s`, oldest wait first, posts `busy` on
  each and settles it `failed` with the outcome `rate_limited` and the reason
  `queue_wait`. It leases one turn at a time (`Store.expire_queued`), as it is next: a
  turn leased and left unrefused would lapse to the reaper and start a fresh wait, so a
  failed note or a drain leaves at most the turn it was posting for. A turn waiting
  behind its requester's own earlier open turn in the thread has not begun to wait, so
  it never expires there.
- **No room in Loom.** A `503 OVERLOADED` goes back to `admitted` after Loom's wait
  (`retry_after_s`, else 5 seconds, at least 1), the attempt not counted and
  `queued_since` kept (`Store.requeue_kept`), so a busy Loom never moves a question to
  `dead`. When the retry would end past `limits.queue_wait_s`, the turn gets `busy`
  instead.
- **Questions per person.** `Store.per_person` counts the person's turns created in the
  last `limits.per_person.window_s` seconds and posted before this one, under a lock per
  person (a transaction-scoped advisory lock on Postgres, `BEGIN IMMEDIATE` on the
  embedded store). From `limits.per_person.questions` on, the first question in the
  window gets `per_person_notice` and the mark `ui.marks.limited`, a later one only the
  mark, and both settle `failed` with the outcome `rate_limited` and the reason
  `limited_notice` or `per_person`. A limited question is never answered later, so a
  notice or mark the platform refused is logged and the turn still settles. Every
  admission pass counts, so a turn whose earlier pass ended before its count, after a
  retryable failure, a lapsed lease or a lost store, is still counted; the count leaves
  the turn's own row out, so a pass run again never counts it twice.
- **Longest question.** 20,000 characters (`limits.MAX_MESSAGE_CHARS`).
- **Largest conversation and workspace.** The `slack` adapter reads a conversation's
  members in 20 pages of 1,000 and the directory in 200 pages of 1,000. The platform
  allows the directory's call about 20 times a minute for the app in a workspace, shared
  by every replica's read, so 200,000 people take one replica 10 minutes to read, and
  `audience.group_check_s` should be longer than that times the replicas. A question in
  a conversation of more than 20,000 members whose members are read cannot have them
  read: the asker reads `check_failed` ("I couldn't check this conversation; please try
  again."), and the turn settles `failed` with the reason `conversation_lookup`, logging
  `members_lookup_failed` with `too_many_members`, or `membership_check_failed` for a
  private conversation the map lists, whose membership check reads them. In a workspace
  of more than 200,000
  people the directory's read fails `too_many_people` and is tried again a period later:
  a group an audience names is never counted, so its answers narrow as for a group with
  someone outside, readiness warns `audience_group_incomplete` with `unchecked`, the
  owner is alerted, and the log shows `directory_read_failed` and `group_check_failed`.
  Members are then looked up alone, at most 32 for a turn: a question in a conversation
  whose members are read and number more is refused `check_failed`, logging
  `members_lookup_failed`, or `membership_check_failed` for a mapped private
  conversation, with `directory_unread`.

## Posting only verified answers

The app reads the whole stream before it posts. Text arrives before its citations, and
the app asks for the correction turn (`loom.citation_retry`), in which Loom takes back
text it streamed (`loom.text_retry`) and writes it again, so nothing is posted from a
text event: the only input of an answer post is `Final`, which holds the corrected text,
the citations Loom verified and the completion. A stream that fails after its text posts
Loom's next step and none of the text.

An answer with nothing to show, such as no text or only markers Loom did not verify,
posts the `empty_answer` entry and settles `failed` with the outcome `error` and the
reason `empty_answer`. An answer Loom's [outbound
screen](../features/memory/conflicts-and-refusal.md#outbound-screen) withheld from the
conversation's audience has no text and counts `withheld.screen` in its coverage: nothing
is posted for the audience, the asker alone gets `withheld_by_screen_block` when the
answer's `screen_withheld` is `block` and `withheld_by_screen` otherwise, neither naming a
count or what was found, and the turn settles `failed` with the answer's outcome
(`no_answer`) and the reason `screen_withheld`.

## Rendering

An answer is built once into neutral blocks (`renderer/compose.py`), split into the
messages the platform takes whole (`renderer/split.py`), and each message is sealed as a
part of the `answer` entry (`inventory.render_parts`).

1. Its markers are numbered and its statements written out on the raw text (see
   [Sources and support lines](#sources-and-support-lines)), and the adapter writes the
   platform's mentions in it as plain names (`Adapter.plain_mentions`).
2. `markdown.parse` reads the text as CommonMark with tables and strikethrough:
   paragraphs, headings, lists, quotes, code blocks, tables and rules, with bold,
   italic, strikethrough and code text. Raw HTML stays literal text, and an image shows
   as a link.
3. A link stays a link only when it is `http` or `https`, names no user, and goes to the
   host and port of a verified citation's link, `ui.docs_base_url` or
   `ui.dashboard_url`; its query and fragment stay only when a cited URL of the same
   page carries the same ones. Any other link, a bare URL in the text included, shows as
   its label followed by its URL as code, which the platform never makes a link.
4. The body is the header, when there is one (under `asker` delivery the question,
   quoted, and a link to it; the late-reply line), then the answer's blocks. The tail is
   the support lines, the `Sources` heading with one line per numbered source, the
   attachments note, the cost footer and the buttons.
5. `split.parts` cuts a block that does not fit one platform block: text at a sentence
   end, else at a space, else at the limit; a list between its items; code only between
   lines, each part a whole code block in the same language, and a line longer than a
   block in parts of its own; a table past the platform's table limits, or on a platform
   that shows none, becomes code. It then packs the blocks into messages, never one
   block across two and never more tables in one than the platform shows in a message.
   Sizes are measured conservatively: the plain text, plus what the adapter's markup can
   add, such as style marks and the URL written twice for a link whose plain text is its
   URL alone, with every escapable character counted as its longest escape; a block
   inside a quote or a list is fitted once, with what its containers add to each of its
   lines.
6. An answer keeps to four messages (`MESSAGES_PER_ANSWER`, not a setting). Past that,
   the end of its body is left out, and the `omitted` line takes its place before the
   tail, which is never left out: "This answer is longer than chat allows; the last
   `<n>` characters were left out.", and with `ui.dashboard_url` the link "Its sources
   and steps" to the answer's run in the dashboard. `loom.chat_app.renderer_omissions`
   counts it with `kind` `answer_cut`.

Each message posts under the fence, in order: a lease lost part-way posts nothing
further, and the turn that takes it over finds some messages without the rest (see
[Resume and the turn key](#resume-and-the-turn-key)). A refusal the platform would
repeat, after a message landed, posts `lost_answer` in place of the rest, as any note in
place of the answer and with the pointer under `asker` delivery, and settles `failed`
with the reason `lost_answer`, logging `answer_part_refused`; when the platform refuses
that note too, the turn settles with the refusal's code. The adapter still cuts a block
over the platform's limit and counts it in `Payload.omitted` (`kind` `block_cut`), a
guard that never fires for a split answer.

## Sources and support lines

`sources.number` turns the answer's citation markers into numbers by the first place
each verified citation appears, `[1]`, `[2]`, and removes the marker of a citation Loom
did not verify, so the answer never points at a source Loom could not confirm. Markers
of one source share its number: a document, a chat discussion included, by its namespace
and reference, a documentation page by its page and anchor, any other by its marker. A
citation the answer never marks gets no number.

A fenced `sql` block the answer shows is a citation but no marker. Loom verifies a
statement only when the answer ran it. A verified statement over document sets is
replaced by the sentence of what it counted,
`Counted documents mentioning "<text>" [n]`, and one over no set by
`Counted from the indexed documents' metadata [n]`; under `ui.show_statements` it stays
as written, after a comment line per set it read. An unverified one is replaced by "(A
statement that could not be checked is left out.)": the post never shows a statement
that did not run as its evidence.

Under the `Sources` heading, each numbered source has one line in the form of its kind,
dates in English month names in UTC:

| Kind                               | Line                                                                                     | Link                                                                                              |
| ---------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| document                           | `[1] Deploy handbook (Mar 2026)`                                                         | its own link, else its page in the dashboard's library under `ui.dashboard_url`, else `(no link)` |
| chat discussion                    | `[1] #deploys, 14 Mar 2026 — "the start of its text"`                                    | the discussion                                                                                    |
| documentation page                 | `[1] Loom docs: docs/guide.md`                                                           | its page under `ui.docs_base_url`                                                                 |
| memory                             | `[1] Memory deploy-freeze, version 3`                                                    | none                                                                                              |
| code                               | `[1] src/deploy.py:42`                                                                   | none                                                                                              |
| live call                          | `[1] List tickets on tickets, fetched 09:30 UTC 14 Mar 2026`                             | none                                                                                              |
| statement over document sets       | one line per set: `[1] Query over documents mentioning "freeze" (12 matched; run <run>)` | none                                                                                              |
| statement over a set no text picks | `[1] Query over the documents of the set incidents (4 matched; run <run>)`               | none                                                                                              |
| statement over no set              | `[1] Query over the indexed documents' metadata (run <run>)`                             | none                                                                                              |
| any other kind                     | `[1] <its marker>`                                                                       | none                                                                                              |

A chat discussion is a `doc` citation whose `discussion` is `chat`, named by its `topic`
(the server's display fields, [assistant](assistant.md)).

Above the sources, the support lines say how far the answer rests on them, from its
`support`:

- `unsupported`: "Some statements are not backed by the cited sources.", or with no
  source "Some statements in this answer cite no source.";
- `unchecked`: "Sources not checked.";
- an answer that wrapped up: "I stopped early; not checked: `<labels>`.", each label
  once, in call order;
- `none`, an answer that found nothing: `Searched: <names>`, then one
  `Not searched: <phrase>` line for each leg that served no read, was not narrowed away
  by the request and withheld nothing. The rule and its cases are the dashboard's
  (`frontend/src/lib/abstention.ts`, `tests/fixtures/abstention_lines.json`), and the
  leg, state and reason words are the server's coverage vocabulary, generated into
  `coverage_words.py`, so both clients show the same sentences for the same answer.
  Then, under `ui.owner_line`, who maintains what it drew on, and under
  `ui.help_pointer` where to get help.

The owner line reads `stewardship.get` acting for the asker (as the app for an
automation; an unmapped person's answer reads none): the responsible steward of the
first cited document, else the steward of the home namespace, within 2 seconds for both
reads. It reads "Maintained by `<steward>`." (a group as `group <id>`), or "No one was
notified." when there is none or the read failed, which logs `owner_line` with the
error.

A question with attachments gets "I can't read attachments (`<names>`); paste the
text.", at most ten names, each cut to 80 characters. Under `ui.cost_footer` the answer
ends with how long it took and its cost when Loom knows it.

## Charts

An answer's charts arrive in `Final`, each a Vega-Lite v5 spec Loom built over a query
result the answer ran, its values the result's rows under the fixed keys `x`, `y` and
`color` ([assistant](assistant.md)). They post after the answer's messages, where the
answer went, in the order Loom sent them (`charts.post_charts`). The withheld note and
the asker's pointer post first, and the turn's signals clear before the first chart is
drawn, so a chart never delays what the asker reads next to the answer. The turn settles
once its charts are posted, under its lease: its pass holds its slot meanwhile, its
`latency_ms` counts them, and a Stop by then is counted `ended`.

1. `check_spec` reads the shape the server writes and nothing else, the dashboard's
   whitelist (`frontend/src/views/assistant/AnswerChart.tsx`): one mark of `bar`,
   `line`, `point` or `arc`, inline values only, no data URL, named dataset or
   transform, at most 10,000 values, and a `y` that is a number or a number written as
   text, as is an `x` on a number scale. An `x` or `color` value that is a list or an
   object (an array, map or tuple column's) is drawn as its JSON text. The app also
   refuses more than 8 series (an arc's categories), the slots of its own palette, so
   no two series share a colour. The dashboard cycles its colours instead, and Loom
   allows up to `assistant_chart_max_series` (at most 20), so a chart over 9 to 20
   series draws in the dashboard and posts as rows in chat.
2. `layout` places one point per value row, in data order, with nothing aggregated,
   sorted or folded: bars side by side within a band, a line per series from left to
   right broken at a gap, a pie clockwise from the top, each slice in its category's
   colour. An x label shows only where it clears the last one shown, as in the
   dashboard, and one at the image's right edge moves inside it. Each title, axis label
   and legend name is drawn on one line, its white space folded to single spaces.
   `render_png` draws it with Pillow, in process, with no network or file access, in a
   worker thread; the wait for the image is bounded at 5 seconds, and a drawing past it
   finishes in its thread and is dropped. Series 1 to 3 draw circles and series 4 to 8
   a square, triangle, diamond, cross and ring, the dashboard's markers, so colour is
   never the only cue.
3. The adapter uploads the image as a file shared with no conversation, its alt text
   the dashboard's accessible name of the chart (`chart_alt`, at most 1,000
   characters). The file is recorded in `marks.posted` (part `chart`) before it shows,
   then the `chart_image` message shows it with the app's metadata, so Delete finds the
   file whatever follows and a chat source leaves the post out of its copies.

A chart that does not pass its check, cannot be drawn within the bound or cannot be
uploaded or posted posts its first 20 rows as a table instead (`chart_failed`,
`chart_upload_failed`), in the dashboard's column order `x`, `y`, `color`, with the
count of rows left out; a spec whose data holds no list of rows posts the header alone.
With `charts.enabled` off every chart posts as rows (`chart_rows`).
`loom.chat_app.chart_fallbacks{reason}` counts each, and a chart never fails its answer.
A chart Loom left out adds a line to the answer's tail, its reason in the dashboard's
words. Both clients' tests hold those lines, a chart's accessible name and the marker
shapes to the same cases (`chat_app/tests/fixtures/chart_words.json`).

## Feedback and delete

The answer's last message carries its buttons (`answer_actions`): thumbs up and down
under `feedback.enabled`, unless the completion says the run takes no label
(`feedback_recorded` false), and Delete, which asks for confirmation. A click or a dialog
sent is acknowledged at intake, then handled by `feedback.Feedback` apart from the turns.

- **A vote** is recorded with `assistant.feedback.submit`, acting for the voter, so Loom
  keeps one label per run and person. Only a person the app maps to Loom may vote; any
  other gets `feedback_refused`. A thumbs-up records `correct`. A thumbs-down opens the
  `feedback_dialog` first, while the platform's trigger is fresh, then records `unsure`;
  the dialog offers `wrong` and `partly_correct` and a note up to the answer's note
  bound, and under `ui.owner_line` names who maintains the home namespace, read within
  a second. A dialog sent with a choice records it, a note alone records `unsure`, and
  neither records nothing. A note Loom refuses as too long, its bound lowered since the
  answer, gets `feedback_note_too_long`, and any other failure `feedback_failed`. The
  voter's first recorded vote on a run is thanked privately, once per process.
- **Order.** Loom keeps the latest label of each run and voter, so a replica sends one
  voter's labels of a run in the order their clicks and dialogs came, each once the one
  before it was handled. A thumbs-down holds its place while its dialog opens, so the
  dialog's label follows the click's `unsure`. Clicks and dialogs that reach two
  replicas are not ordered against each other.
- **A Loom that does not serve the op** (an unknown op, or a 404 with no code) leaves the
  vote in `chat_feedback_fallback`: one value per run and voter, under the voter's
  platform id, a later vote replacing it, and never a note. Retention and `forget`
  delete these rows.
- **Delete** is allowed to the asker and to a workspace admin, read afresh at each click
  (`delete_refused`, `delete_failed` when the read fails). It deletes the answer's
  messages and charts, files included, from `marks.posted`, a post already gone
  counting as deleted, and forgets there only those it deleted. The clicked message,
  the one with the buttons, goes last and only once all the others went, so a post the
  platform kept is found by the next click. Once the turn's row aged out only an admin
  may, and only the clicked message goes.
- **Delete while the charts post.** Delete reads `marks.posted` again once it forgot
  the answer and deletes what was recorded since. The charts' poster reads it before
  each chart and after the last: once the answer is gone it posts no further chart and
  deletes the charts recorded after Delete's second read. Every chart is recorded
  before that check, so either Delete or the poster finds it, and no chart outlives its
  answer with no button left to remove it.

`loom.chat_app.answer_feedback{value}` counts the votes and
`loom.chat_app.deletions{result}` the clicks on Delete. Their log lines carry the label,
the result and the kind of conversation, never the voter, the clicker or a note.

## Failures

`classify` decides what a turn does after Loom refused or failed its question. The asker
reads Loom's own next step (`detail.next_step`), never a sentence the app maps from a
code, and the outcome and reason the turn settles with are Loom's, as bounded
identifiers.

| Loom answered                                           | The turn                                                                                                                                |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `409` `completed`, with no answer post found            | posts `lost_answer`; `failed`, outcome `duplicate`, reason `completed`                                                                  |
| `409` `running`                                         | back to `stored` after `store.lease_ttl_s`                                                                                              |
| `503` `OVERLOADED`                                      | back to `admitted` after Loom's wait, the attempt not counted; `busy` once the retry would pass `limits.queue_wait_s`                   |
| `403` `AUTH_INSUFFICIENT` with reason `subject_refused` | posts `revoked`; `failed`, outcome `refused`, reason `subject_refused`                                                                  |
| no answer at all: a cut stream, an unreachable server   | back to `stored` after its backoff; `dead` at `store.max_attempts`                                                                      |
| an error with a next step                               | posts `loom_failure` with the next step and the request id; `failed` with Loom's outcome and reason (the code when Loom sent no reason) |
| an error with no next step                              | posts `unavailable`; `failed`, outcome `error`, reason the code                                                                         |

`loom_failure` adds "For help: `<pointer>`." from `ui.help_pointer` when the outcome is
`refused`, `disabled` or `misconfigured`: asking again cannot change those. A turn Loom
refused as misconfigured counts `loom.chat_app.misconfigured_turns`: the asker's note
says the team has been told, and this counter is how the team is told. No other part of
the error, its message, its other detail keys or a stack, reaches a post or a log line.
`chat_app/tests/fixtures/outcomes.json` holds one case per row of the assistant's
outcome table (`tests/unit/test_chat_app_outcomes_fixture.py` keeps it current), and the
chat app's suite checks the post of each.

## Progress and Stop

Once a turn passed its checks, its admission pass places the first signals, before the
turn waits for a slot or for the asker's earlier turn, so the asker sees the question
taken while every slot is busy (`Progress.begin`). A turn behind the asker's earlier
turn in the thread places only the start mark and, under `thread` delivery, the status
at admission; its progress message is posted when its answering pass starts:

| Delivery | In the conversation                                                                                                                                                   | In the asker's direct conversation |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- |
| `thread` | the `ui.marks.start` mark on the question; the platform's session status `processing` in its thread, where the platform shows one; the progress message in the thread | nothing                            |
| `asker`  | the `ui.marks.start` mark on the question alone                                                                                                                       | the progress message               |

The progress message (`progress`) holds one line, the newest step of the answer, and a
Stop button under `ui.stop_button`; it never holds answer text. The line is the step's
label from Loom, such as "Searching Issues, Wiki", else its phase's words, such as
"Reading…", else "Working on your question…", which is also what a server that sends no
step labels shows. While the turn waits for a slot it says it is queued. Loom streams
the steps as it takes them, so the message tells what the answer is doing while nothing
of the answer is posted. The first line after the post goes out at once; later ones at
most once every 3 seconds per turn, the newest winning. A rate-limited update holds
every progress update of the replica until the platform's wait ends, and an update the
platform refuses is dropped and counted; the answer and the clear are never held or
dropped. The progress message's post never waits out a rate limit either: a refused
post is dropped, and when the admission pass dropped it the answering pass posts it.
The admission pass records the phase of the line it posted or showed, queued or at
work, and the answering pass reads it once: it sends no line the message already shows,
so its first step is the update that goes out at once. While the answer runs,
the session status is set again every minute.

Each signal is claimed in the turn's `marks.open` before it is placed: `start` and
`status` before the call, `progress` right after its post. Two callers never place two
of anything, and a turn picked again, on any replica, reuses what an earlier attempt
placed; of two progress messages posted at once, the one claimed second is deleted.
Under `asker` delivery the pass holding the progress message records its direct
conversation in `dm_conversation`, so a turn resumed before its answer was recorded
looks for it there; when the pass that posted it lost its lease before the record, the
next pass that takes the message records it. An admission pass may send the answer
elsewhere than an earlier one did, as to the asker alone once a guest joined while the
turn waited to be tried again. Its signals then move: the progress message is deleted
and posted again where the answer now goes, and under `asker` delivery the status an
earlier pass set is set idle. A pass whose lease lapsed may still claim its progress
message, where it sent the answer, before the current pass claims its own: the current
pass deletes both and shows none, and `dm_conversation` never names the question's
conversation. Loom reads for `asker` delivery with the asker's own reach, so no step
label of it reaches the conversation.

Every exit clears the signals (`Progress.settle`): the answer posted, a refusal or
failure after the checks, a dead turn, a lost answer and a Stop. The progress message is
deleted, the session status set idle unless another running turn holds the same
session, and the start mark replaced by `ui.marks.done` (posted) or `ui.marks.failed`
(failed or dead): the end mark is claimed and placed first, and the start mark removed
only once it is, so the question always shows one. The clear runs after the terminal
write, so a replica stopped in between never answers the turn twice. An answer with
charts clears them before its charts instead, once its messages are posted and
recorded, so a pass that resumes the turn finds them and posts nothing again. A call
that finds the post or the reaction already gone counts as done, and one that finds the
conversation gone or left is given up and logged `settle_gave_up`. A retryable failure
is tried twice more at once, a rate limit waited out up to 5 seconds a time; any other
failure, or one that persists, is left in `marks.open`. A sweep on every replica, a loop
of its own beside the reaper's, retries the ended turns that still hold an open signal
(`settle_leftovers`), each after 5 × 2^n seconds, at most 600, and after 20 tries
forgets it, counted as `abandoned`. The sweep tries each clear once a pass, its backoff
being the retry, and claims no more turns once a pass ran 10 seconds. It reads each
claimed turn again just before its clear, and leaves one that `chat-app replay` sent
back since the claim to the replay's passes, which reuse its signals. It keeps the
backoff in `next_attempt_at`, which no pick reads once a turn ended, and recording or
clearing a signal leaves `updated_at` alone, so a dead turn keeps the time it died,
which `chat-app replay --list` orders by. A turn the reaper moves to `dead` is cleared
by the sweep alone, so a platform slow to clear never holds the reaper. A drain or a
lost lease clears nothing: the turn's next holder owns its signals.

`chat-app replay` sends a dead turn back with no Stop and no settle attempts. Its
`marks.open` drops an end mark still to place, since the replay ends with its own, and
records the `ui.marks.failed` mark the turn's death left as `replayed`: the replay's
start mark replaces it, so the question shows one end mark once the replay ends. A
replay that ends with no start mark placed, as when it finds the answer an earlier
attempt posted or is stopped while it waits, places its end mark first and then removes
the recorded one when they differ. A replay records no first-signal time: its question
was asked long before.

A Stop is a click on the Stop button (`action` `stop`, its value the turn id) or the
platform's own stop of the session, whose thread names the turn. Only the asker stops a
turn: anyone else's click gets `stop_refused` privately, and the answer goes on. The
replica that received the Stop records it in the turn's `stop_requested_at`:

- A turn that waits ends there, with no Loom call: the replica leases it out of its
  wait, so of two Stops, or a Stop and a pick, one alone ends it. It posts `Stopped.`,
  and the turn settles `posted` with the outcome `stopped`. A turn picked after its
  Stop ends the same way, before its checks, and so does one whose wait for a slot ran
  out after it.
- The replica running a pass of the turn sees the Stop at once when it reached it, and
  otherwise at its next poll, every 0.5 seconds while it runs turns. A pass with no
  answer running ends the turn rather than hand it back to wait, and asks Loom nothing
  once stopped. One running the answer cancels the stream, which closes the response
  within 2 seconds, so Loom stops the answer and records it as cancelled. Either posts
  `Stopped.` where the answer would have gone and settles the turn `stopped`, with the
  reason `button`, `platform` or `remote`.
- An answer whose stream ended first is posted whole, and a Stop that reaches the
  replica posting it is counted `ended`.

A click on a progress message whose turn already ended deletes that message: one is left
only when a process stopped between posting it and recording it.

## Commands without a model call

A direct message whose whole text, stripped and with case folded, is one of the
`ui.commands` words (`help`, `sources` and `status` unless configured; `""` turns one
off) is a command (`commands.match`). It is a turn like a question: it passes every
check of [Checks before Loom](#checks-before-loom), counts against `limits.per_person`
and keeps the asker's order in its thread. Its reply is the turn's answer, posted with
the app's metadata (no run id, part `answer`), and the turn settles `posted` with the
outcome `command` and the command as its reason. The admission pass answers a command
with no answer slot, unless it waits behind the asker's earlier open turn in the thread;
then the answering pass answers it. The same word with more text, or in a channel
mention, is a question; a direct conversation of several people refuses it with
`group_dm`, as it refuses a question; and a replica that is not ready answers a command
with the unavailable note, as it answers a question.

- `help` replies with the welcome text, the command words that are on and the help
  pointer, with no Loom call.
- `sources` lists the asker's catalogue view.
- `status` says whether answers run: `unavailable` while a readiness check fails;
  `slow` while a turn has waited for a slot over half of `limits.queue_wait_s`
  (`State.slot_wait_s`, which the readiness pass reads with `Store.slot_wait`), or while
  Loom refused a request of this replica for want of room (`OVERLOADED` or
  `RATE_LIMITED`) in the last 300 seconds (`LoomClient.no_room_within`, on the clock
  that kept the refusal's time); `normal` otherwise. The wait is that of the turns
  `Store.expire_queued` takes: a follow-up held back by its asker's earlier open turn in
  the thread waits for that turn, not for a slot, and a retry's wait starts at its next
  attempt. Its second line names the namespaces of the answer set the asker's view
  lists a source of, in the answer set's order. A namespace the asker cannot read lists
  no source, so it is never named; with no view, or no such source, the line names none.
- An asker Loom refuses to act for at the catalogue read (`AUTH_INSUFFICIENT` with
  reason `subject_refused`: the person is revoked or deprovisioned) gets what a question
  of theirs gets: `sources` and `status` post `revoked` and settle `failed`, outcome
  `refused`, reason `subject_refused`.

**The catalogue view** (`catalog.Catalog.view`) is read with `knowledge.catalog`, made
as an answer is asked: acting for the person, as the app for an automation, or as the
app naming an unmapped person. Each read names the home namespace, which the op checks
the caller reads, and up to 20 more of the answer set in its order, the op's bound
(`catalog.CATALOG_NAMESPACES_MAX`, which `chat_app/tests/fixtures/wire.json` holds to
the server's), so a larger answer set takes a read per 20, all sent at once; the home
namespace's cards come from the first read. A read asks for no items and only the
`pending_notice` part of each card, and never follows the answer's `next`: the view
holds the first 20 sources of the first pages and how many more those pages list. A
failed read fails the view. `AUTH_INSUFFICIENT` with reason `subject_refused` refuses
the person instead, as Loom refuses a question of theirs. Neither is kept. Any other
`AUTH_INSUFFICIENT` means Loom refused the home namespace to whom it reads for, which no
retry changes, so the view lists no source. A source shows its name and the first
sentence of its description, at most 160 characters, as plain text: nothing Loom or a
person wrote is parsed as markup.

A channel waiting for confirmation before Loom reads it comes from a card's
`pending_notice`. Only one whose `private` is `false` is a candidate, a missing field
counting as private, and of those the 10 that have waited longest; one whose wait has no
recorded start comes after the dated ones and is listed with no age. Each is listed only
once the platform says the asker is a member (`audience.Directory.member_ids`, kept per
conversation for `audience.membership_cache_s`, the cache the audience reads). A lookup
that fails leaves the channel out, so the list fails closed: no one learns of a channel
they are not in. A failed lookup is not kept. When it can succeed later
(`PlatformError.retryable`), neither is the view it left the channel out of, so the
channel shows once the platform answers again. One the platform refuses for good, such
as `too_many_members` or `channel_not_found`, counts as no member, and the view is kept
as any other: it is looked up again with the next view. An automation has no
membership, and lists none.

The view is kept per process for 600 seconds by a monotonic clock, which a step of the
wall clock does not move, at most 10,000 views, the oldest dropped first; a failed read
is not kept. Its key is the platform person (workspace and member id) and whom Loom
reads for (the asker's kind and subject or member id), never a subject alone: two
platform people who map to one subject keep a view each, and one person's view is never
shown to another. A process serves one answer set, so the key needs none. A source the
asker gains or loses, or a channel an admin confirms, shows within ten minutes.

**The Home and the welcome** are platform events that are not turns: intake acknowledges
each, then hands it to `home.Home`, which runs it as a task of its own, eight at a time
per replica. Opening the Home checks the replica's readiness, the identity decision and,
for a mapped person, Loom's confirmation that it acts for them, reads the person's
catalogue view, the one the sources command reads, and publishes the `home` entry, or
`home_limited` with why the sources are not listed (`Adapter.publish_home`): a refusal,
the identity decision's or the catalogue read's, shows the sentence a question of the
person's would get and counts `refused`. A view is no message: it carries no metadata
and is never part of a conversation's history. A bot gets none, an automation
`identity.automations` lists included. A new conversation in the platform's agent view
gets the configured suggested prompts (`Adapter.set_prompts`, at most four) and the
`welcome` entry, posted with no turn (`inventory.post_untracked`), once per conversation
within an hour on a replica, with no Loom call. A redelivery that reaches another
replica may post a second welcome: no row is stored for a message that holds no
question.

**Only stable ops that read.** `knowledge.catalog` is the only op these call, besides
the `/v1/whoami` confirmation every question makes.
`chat_app/tests/test_ops_contract.py` holds each op they call to the `stable` maturity
and `read_only`, never the assistant, and the command set to these three reads.

The welcome text, `ui.home_markdown_file` or the inventory's `welcome_default`, is the
one text outside an answer the app reads as Markdown: an inventory `markdown` node fills
only `{welcome}`, and keeps the operator's links. A source's name and description and a
channel's name fill plain nodes. Nothing splits a command reply or the welcome, so the
config load refuses a welcome whose blocks, with the help reply's one line more, exceed
one message of the platform (`split.Limits.blocks_per_message`), that holds two
tables, which one message cannot show, or whose table the platform would show as a
table past the bounds an answer's table keeps (`split.table_fits`: the rows, the
columns and the cell text one message takes).

## Adapters

An adapter implements `base.Adapter` for one platform. The core reads it only through
that protocol and never imports an adapter's package (`chat_app/tests/test_core_neutral.py`).
The core suite runs on two unlike in-memory platforms. A package under
`loom_chat_app/adapters/` is an adapter of that name, with `factory(cfg)`,
`REQUIRED_CREDENTIALS` (the `platform.credential_files` names it needs, checked at
config load) and `render(doc)`; `adapters.register` adds one from outside the package.

The first chat platform's adapter, `slack`:

- **Events** arrive over the platform's socket mode, an outbound websocket opened with
  the app-level token (`events.SocketEvents`), so the app takes no inbound traffic from
  the platform: a message in a direct conversation with the app (`message.im`), its
  edits, which say whether they added the app's mention, and a mention of the app in
  any conversation (`app_mention`). A subscription to mentions alone delivers no edit,
  so an edit in a channel asks nothing. A mention names no kind of conversation, so the
  conversation's lookup, never the event, tells a direct conversation of several people
  from a channel. A person stopping the app's session (`agent_session_stopped`) and a
  click on its Stop button, an interaction whose action id is `loom_stop`, are Stops; a
  click on another of its buttons, action ids starting `loom_`, and a dialog sent, whose
  callback id names its entry after `loom_`, go to the answer's buttons. A person opening
  the app's Home tab (`app_home_opened` on the `home` tab; the messages tab maps to
  nothing) and starting a conversation in the agent view (`assistant_thread_started`, its
  conversation and thread) go to `home.Home`. An
  envelope is acknowledged once intake stored its turn, and any envelope the app does
  not answer at once. When the platform asks for a new connection it is opened at once;
  after any other end the next waits 2, 4, 8 … seconds, at most 30, jittered.
- **Calls** go through `calls.WebApi`, which sends each method of `calls.METHODS` with
  its token. A rate-limited call waits the platform's `Retry-After`, at most 30 seconds,
  up to three times, except the signals' calls (`chat.update`, `chat.delete`,
  `reactions.add`, `reactions.remove`, `agents.sessions.setStatus` and the progress
  message's `chat.postMessage`, sent with `WebApi.call_now`), which raise
  `PlatformRateLimited` with the wait at once: the core decides how long a signal may
  wait. A failure raises `PlatformError` holding
  only the platform's error code, retryable for a transient code or a 5xx. `SETTLED`
  names the codes after which a clear is done (`message_not_found`, `no_reaction`,
  `already_reacted`, `thread_not_found`), and `GONE` those after which nothing is left
  to clear (`channel_not_found`, `not_in_channel`, `is_archived`).
- **Scopes.** `METHODS` names the bot scopes each method needs and `scopes.EVENTS` those
  of each event. `scopes.scope_problems` holds them, the methods the code calls and
  `manifest.yaml`, the app's manifest, to one another: the manifest asks for exactly the
  scopes the adapter uses (`chat_app/tests/adapters/test_slack_scopes.py`).
- **Conversations.** `conversation` reads `conversations.info`: a direct conversation,
  one of several people, a private or a public channel, and shared when it is shared
  with, or pending to, another organisation. A direct conversation is also shared when
  its other party is a stranger to the workspace, or belongs to another workspace that
  is not part of the organisation of several workspaces the app is installed in
  (`auth.test`'s organisation id against the person's), as a channel shared within that
  organisation is not shared.
- **Private posts and marks.** `post_private` posts with `chat.postEphemeral`, which only
  the asker sees, in the question's thread. `mark` adds a reaction to the question, and
  a reaction already there is no failure; `unmark` removes it (`reactions.remove`).
- **Progress.** `update` (`chat.update`) replaces a post's blocks and keeps its metadata,
  and `delete` (`chat.delete`) removes it. `set_status` sets the session status of a
  thread in a direct conversation or a channel (`agents.sessions.setStatus`, `processing`
  or `active` for idle), naming its title, at most 200 characters, and the asker only
  when the call starts the session.
- **Home and prompts.** `publish_home` publishes an entry rendered for the `home` place
  as the person's Home tab (`views.publish`), and `set_prompts` offers at most four
  suggested prompts in a new conversation's thread
  (`assistant.threads.setSuggestedPrompts`, which needs `assistant:write`).
- **Reading messages.** `message` and `thread` read `conversations.replies` with the
  messages' metadata, a thread page by page, and render a message through `text.render`;
  `thread` renders, newest first, only the messages the history may send, and leaves the
  rest bare (`text.bare`). Display names (`users.info`) and conversation names
  (`conversations.info`, a public channel's only) are kept per process for 600 seconds,
  and so is a lookup the platform refused, which then shows the mention's label or a
  neutral word without a new call. `count_since` reads the messages after a time, the
  conversation's (`conversations.history`) at its top or the thread's, page by page up
  to the count asked for and at most 2,000 messages. `permalink` builds a message's link
  from the workspace URL `auth.test` names.
- **Posts** (`chat.postMessage`) carry the app's metadata as the message's metadata
  (event type `loom_answer`), turn off link and media previews, and set `parse: none`
  and `link_names: false`, so the platform adds no link or mention of its own.
  `find_post` reads the thread with its metadata and keeps the app's own posts (its bot
  id, from `auth.test`) whose payload names the turn and the part `answer`. A chat
  source in Loom leaves posts so marked out of its copies.
- **Rendering** (`blocks.render`, within `blocks.LIMITS`: 50 blocks and 3,000 characters
  a block, 12,000 characters of text, one table and 10,000 characters of table cells a
  message, 20 rows and 20 columns a table): a paragraph, heading, list, quote or code
  block is a `section` of `mrkdwn` text, with `verbatim` set; a table is a `table` block
  of `raw_text` cells; a rule a `divider`; small print a `context` block; buttons one
  `actions` block, each with the action id `loom_` and its action. Every text node is
  escaped (`&`, `<`, `>`), so no answer, title or name can write a broadcast, group or
  user mention or a link, though the platform still reads style marks such as `*` and
  `_` in `mrkdwn` text; a link is only a vetted `ir.Link`, written `<url|label>` with
  `|`, `<` and `>` in the URL percent-encoded. A block of a section takes the section's
  id and its number from 0, such as `loom_sources_1`, so the history reading of an
  answer leaves its header out and finds its sources. The plain-text fallback is the
  escaped plain text of the whole message. A document for the `home` place renders as a
  Home view, `{"type": "home", "blocks": [...]}`, with no fallback.

## Messages

Every message the app posts is an entry of the message inventory,
`chat_app/loom_chat_app/messages.yaml`, a list of entries:

| Key          | What it holds                                                                                                                                                                                                                                                                                          |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `id`         | the entry's name, `^[a-z][a-z0-9_]{0,47}$`, unique                                                                                                                                                                                                                                                     |
| `trigger`    | when the app posts it                                                                                                                                                                                                                                                                                  |
| `visibility` | who sees it: `thread` (the conversation), `private` (the asker alone), `dm` (the asker's direct conversation with the app), `owner` or `home`                                                                                                                                                          |
| `template`   | one node per item: `text` (a paragraph), `lines` (a paragraph a line) or `context` (small print), escaped so it writes no mention or link, `markdown`, `table` (a row per line, cells split by tabs), or an image item that names its `image` file, `alt` text and `title`; none on a `composed` entry |
| `composed`   | `true` for the answer, built from Loom's answer ([Rendering](#rendering)), with no template; its example names the answer's parts                                                                                                                                                                      |
| `buttons`    | optional buttons after the nodes, each with its `text`, the `action` a click asks for, the `value` it carries, a `style`, its name in words when the text is a symbol (`label`) and what the platform asks before it sends the click (`confirm`)                                                       |
| `words`      | optional fixed texts a var takes, by name, such as the progress message's words for each step phase, or a dialog's title, fields and options                                                                                                                                                           |
| `example`    | a value for each `{var}` the template and the buttons name, and for no other key                                                                                                                                                                                                                       |

A `home` entry is a person's Home view. A `markdown` node fills only `{welcome}`, the
operator's text, parsed with its links kept. The file is refused when an id repeats, a
key, node kind, button style or visibility is unknown, a var is not a plain `{name}`, a
word fills a var, a `markdown` node fills another var, or the example's keys differ
from the vars the entry fills. A button whose value fills in empty is left out.

A post is rendered once into a neutral form and once into the platform's payload
(`inventory.render`):

1. `inventory.document` fills the vars into the entry's template: a `Document` of
   paragraph and context blocks, then one actions block of its buttons
   (`renderer/ir.py`). A node that fills in empty is left out. A missing var or an
   unknown entry raises `InventoryError`. The answer's blocks come from
   `compose.answer_document` instead, one `Document` per message
   (`inventory.render_parts`).
2. The adapter's `render` turns the document into a `Payload`: the platform body, a
   plain-text fallback and the count of characters left out under the platform's limit.
3. The inventory seals the payload into a `Rendered`, which also keeps the entry, the
   place and the vars; an answer message's vars add its `part`, `k/n`.

Every adapter posting method takes a `Rendered`, and building one without the seal
raises `TypeError`, as does `dataclasses.replace` on one unless the call passes the seal
again. Only `renderer/ir.py`, which makes the seal, and `inventory.py`, which uses it,
name it (`chat_app/tests/test_seal.py`), so nothing but an inventory entry can be
posted. A `Rendered` keeps its entry's visibility as its place, except where the
call names one: `dm` for the answer and its notes under `asker` delivery, and `owner`
for an owner alert.

`{help}` is `inventory.help_text(ui.help_pointer)` where an entry names it: " For help:
`<pointer>`." or nothing.

| Entry                             | Visibility | Posted when                                                                                                                 |
| --------------------------------- | ---------- | --------------------------------------------------------------------------------------------------------------------------- |
| `answer`                          | `thread`   | Loom's answer, once the stream completed, with its numbered sources, in one to four messages                                |
| `empty_answer`                    | `thread`   | Loom completed the answer with nothing to show                                                                              |
| `loom_failure`                    | `thread`   | Loom refused or failed the question with a next step for the asker                                                          |
| `unavailable`                     | `thread`   | the replica is not ready; Loom failed with no next step, refused the app's setup or broke the echo; or the audience changed |
| `lost_answer`                     | `thread`   | Loom answered 409 `completed` and no answer post of the turn exists, or only part of the answer posted                      |
| `unmapped`                        | `private`  | the platform has no verified email for the asker in the config's domains                                                    |
| `group_dm`                        | `private`  | the question was asked in a direct conversation of several people                                                           |
| `shared_conversation`             | `private`  | the conversation is shared with, or pending to, another organisation                                                        |
| `check_failed`                    | `private`  | a lookup of the conversation or its members failed, or it has too many members to read or to look up alone                  |
| `guest_refused`                   | `private`  | the asker is a guest of the workspace                                                                                       |
| `revoked`                         | `private`  | the platform deactivated the asker, or Loom refuses to act for them                                                         |
| `no_grant`                        | `private`  | Loom says the asker holds no grant of their own on a namespace the app answers from                                         |
| `per_person_notice`               | `private`  | the asker's first question past `limits.per_person` in the window                                                           |
| `question_too_long`               | `private`  | the question is over 20,000 characters                                                                                      |
| `question_empty`                  | `private`  | the question has no text once the app's own mention is removed                                                              |
| `busy`                            | `private`  | the question waited for an answer slot longer than `limits.queue_wait_s`                                                    |
| `delivered_pointer`               | `private`  | the answer, or the note in its place, went to the asker's direct conversation                                               |
| `withheld_for_audience`           | `private`  | the audience left out sources the asker may read                                                                            |
| `withheld_by_screen_block`        | `private`  | Loom's outbound screen withheld the answer from the audience for what it holds                                              |
| `withheld_by_screen`              | `private`  | Loom's outbound screen could not check the answer for the audience, so withheld it                                          |
| `owner_audience_map_public`       | `owner`    | a conversation `audience.map` lists is public                                                                               |
| `owner_audience_group_incomplete` | `owner`    | full members of the workspace are outside an audience's group                                                               |
| `owner_audience_group_unchecked`  | `owner`    | an audience group's count failed, or none succeeded for two periods and none runs                                           |
| `owner_loom_misconfigured`        | `owner`    | Loom refused an answer as misconfigured, the first time since an answer was posted                                          |
| `progress`                        | `thread`   | a turn passed its checks, and each newer step of its answer; deleted when it ends                                           |
| `stopped`                         | `thread`   | the asker stopped the answer                                                                                                |
| `stop_refused`                    | `private`  | someone other than the asker clicked a Stop button                                                                          |
| `queued_note`                     | `thread`   | a question waits for the asker's earlier one in the thread; private under `asker`                                           |
| `dm_cap`                          | `thread`   | a thread of a direct conversation is past `threads.dm_message_cap` human messages                                           |
| `dm_header`                       | `dm`       | the start of an answer delivered to the asker: the question, quoted                                                         |
| `dm_header_link`                  | `dm`       | the label of the link to the question, after `dm_header`                                                                    |
| `late_reply`                      | `thread`   | the start of a late answer: 2 to 100 messages were posted since its question                                                |
| `late_reply_one`                  | `thread`   | the start of a late answer: one message was posted since its question                                                       |
| `late_reply_many`                 | `thread`   | the start of a late answer: more than 100 messages were posted since its question                                           |
| `command_help`                    | `thread`   | the help command: the welcome, the command words and the help pointer                                                       |
| `command_sources`                 | `thread`   | the sources command: the asker's sources and the channels waiting for confirmation that they are in                         |
| `command_sources_none`            | `thread`   | the sources command, when the asker's catalogue lists no source                                                             |
| `command_sources_unavailable`     | `thread`   | the sources command, when Loom did not answer the catalogue read                                                            |
| `command_status`                  | `thread`   | the status command: whether answers run, and the namespaces the asker's catalogue lists                                     |
| `home`                            | `home`     | a person opened the app's Home: the welcome and their sources                                                               |
| `home_limited`                    | `home`     | a person opened the app's Home: the welcome and why their sources are not listed                                            |
| `welcome`                         | `thread`   | a person started a new conversation with the app in the agent view                                                          |
| `chart_image`                     | `thread`   | a chart of the answer, as an image, right after it                                                                          |
| `chart_rows`                      | `thread`   | a chart of the answer, as its rows, while `charts.enabled` is off                                                           |
| `chart_failed`                    | `thread`   | a chart of the answer that could not be drawn, as its rows                                                                  |
| `chart_upload_failed`             | `thread`   | a chart of the answer whose image could not be uploaded or posted, as its rows                                              |
| `feedback_dialog`                 | `private`  | a thumbs-down on an answer: the dialog of what was wrong, for the voter alone                                               |
| `feedback_refused`                | `private`  | a vote from a person the app cannot map to Loom                                                                             |
| `feedback_thanks`                 | `private`  | the voter's first recorded vote on an answer                                                                                |
| `feedback_failed`                 | `private`  | Loom refused or failed a vote                                                                                               |
| `feedback_note_too_long`          | `private`  | Loom refused the dialog's note as longer than its bound, lowered since the answer                                           |
| `delete_refused`                  | `private`  | someone other than the asker or a workspace admin clicked an answer's Delete                                                |
| `delete_failed`                   | `private`  | the workspace admin check or a delete of an answer failed                                                                   |

The parts of an answer are entries of their own, each posted only inside an `answer`
message: `omitted`, `omitted_link`, `sources_heading`, the `source_*` lines, the
`statement_*` sentences and comment lines, `support_uncited`, `support_unsupported`,
`support_unchecked`, `wrapped_up`, `wrapped_up_bare`, `searched`, `not_searched`,
`owner`, `owner_none`, `help_pointer`, `attachments`, `attachments_more`, `cost_footer`,
`cost_footer_unknown` ([Sources and support lines](#sources-and-support-lines)),
`chart_dropped` and `answer_actions`. `chart_more_rows` is part of a chart's rows and
`chart_alt` an image's alt text ([Charts](#charts)). The lines of the command replies and
the Home are too: `welcome_default`, `command_words`, `status_answer_set`,
`status_answer_set_unread`, `sources_card`, `sources_more`, `sources_more_nolink`,
`sources_waiting`, `sources_waiting_channel`, `sources_waiting_channel_undated` and
`sources_waiting_days`.

`chat-app preview <id>` prints the payload an adapter posts for an entry, from the
entry's example or `--var k=v`, with no credential and no network call
(`inventory.preview`); for the answer, the payload of each of its messages, composed and
split from the example answer as a live one is, under the default `ui` settings. A post
to `private` in a direct conversation is a reply in the question's thread, which only
the asker and the app see. In any other conversation it is a message only the asker sees
(`Adapter.post_private`), which carries no metadata and is not recorded in
`marks.posted`. Under `asker` delivery the answer, its notes, the progress message and
`Stopped.` take the place `dm`, the asker's direct conversation with the app; an `owner`
entry goes to `identity.owner_contact`'s.

## Drain

On SIGTERM or SIGINT the replica stops reading events and both pickers, and gives the
turns in flight `store.shutdown_grace_s` to end. It cancels the rest: each goes back to
the state it was picked from, `stored` or `admitted`, without counting the attempt, so
rolling restarts never move a healthy turn to `dead`. Then the background loops stop and
the store closes. An error that ends intake, such as a refused acknowledgement or the end
of the adapter's events, is logged as `intake_ended` with its class, drains the same way,
and the replica then exits with that error. When the adapter's events ended
(`intake.IntakeEnded`), `chat-app serve` exits 4 instead, so a supervisor that restarts
on failure starts it again.

## Store modes

| Mode     | Chosen by                                                  | Replicas    | Notes                                                                                                                                                                                                                            |
| -------- | ---------------------------------------------------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Postgres | `store.dsn_file` names a file holding the DSN              | two or more | a pool of `limits.inflight_per_replica` + 4 connections; the DSN is read at start; a connection error is `StoreUnavailable`                                                                                                      |
| Embedded | no `store.dsn_file`; the SQLite file `store.embedded_file` | exactly one | one connection on one worker thread; each call is one `BEGIN IMMEDIATE` transaction; WAL with `synchronous=FULL`; times are fixed-width ISO-8601 UTC text, so comparing them as strings compares the times; SQLite 3.37 or later |

A store's tables come from the numbered files under
`chat_app/loom_chat_app/store/migrations/<backend>/`. At start a replica applies each
file above the `schema_version` in `chat_app_meta`, then records the version: on
Postgres under a transaction-scoped advisory lock, so two replicas starting together
apply each file once, and on the embedded file in one `BEGIN IMMEDIATE` transaction.
Changes are additive, and a store a newer build migrated is used as it is, so two builds
can share one store during a rolling restart.

## Retention and forget

- Once an hour a replica tries to claim the daily `retention_sweep` row in
  `chat_app_meta`; one replica a day wins. It deletes turns and fallback feedback rows
  created more than `store.retention_days` ago, in batches of 1,000 rows.
- The same claim deletes the records of private lines older than 90 days, the longest
  interval a line repeats at, and the PKCE verifiers unwritten for a day: a consent link
  lives an hour at most, and `person_grants` writes a person's verifier back after every
  call that answers a link.
- `chat-app forget --person ID [--workspace W]` deletes a person's turns, fallback
  feedback rows, delegation rows and prompt records for the configured platform, in one
  workspace or all of them, in one transaction. `ID` is the person's platform member id.
  A serving replica's catalogue views are in its memory, which `forget`, a process of
  its own, does not reach: each ends within 600 seconds
  ([Commands without a model call](#commands-without-a-model-call)).

## What the store never holds

The store has five tables: `chat_turns`, `chat_feedback_fallback` (a feedback value per
run and voter), `chat_delegation` (a person's refresh grant and PKCE verifier),
`chat_prompts` (when a private line of a kind last went to a member) and
`chat_app_meta` (the schema version and the daily claims). Their rows hold platform ids,
enums, counts and times. No table holds message, question, answer or note text: the
answering pass reads the person and the question from the platform, and a deleted
question settles `failed` with the outcome `skipped` and the reason `question_gone`,
posting nothing. `marks` holds the platform ids of the turn's posts, of its open
signals and the names of its marks only. The asker's
email appears only in a `chat_delegation` key, `grant:<email>` or `verifier:<email>`,
which is the SDK's, beside the platform, workspace and member id the row was written
for; `forget` deletes by the member id. A refresh grant reads nothing on its own: each
exchange also proves the bot's key.

The app logs one JSON object per line on stderr. A line carries ids, enums, counts and
exception class names (`logs.FIELDS`), never message text, the requester's id or an
exception's message.

The app talks to no ClickHouse and touches no Loom table, so Loom's erasure census does
not cover it: `chat-app forget` and the retention sweep remove its rows.

## Readiness and deployment

`Readiness` (`readiness.py`) runs one pass at start and then one every
`readiness.check_interval_s`. A pass reads three answers once and shares them: the app's
own `/v1/whoami` with `?ceiling_access=true`, a `/v1/whoami` acting for
`identity.canary_subject`, and `ops.capabilities`. Then every check runs at once, each
within 5 seconds, and a check that raises, runs out of time or reads an answer that could
not be read fails under its own name with the detail `unread`, which the log shows as
`token_invalid:unread` and the status file leaves out; a 401 is an answer, and fails
`token_invalid` with none. The checks and their fixes are listed in
[chat app operations](../operations/chat-app.md#readiness). They cover what an answer
relies on and a static config cannot show: the event connection, Loom's health, the
store, the token's validity, roles, namespaces and remaining life, Loom's trust in the
app and how it acts for a person, the platform scopes, the fields of Loom's contract
the app sends or reads, and the embedded store's owner. The checks that read what Loom
answers only a trusted caller (how it acts for a person, the ceiling's access) pass until
Loom trusts the app, so an untrusted app fails `not_trusted_caller` alone. The adapter
counts how long its event connection has been down, from the start of `events()` or
from the close of an open connection, so a replica that has not opened it yet, such as
one waiting for the embedded store, is not down.

`State.ready` is false while any check fails, and `Readiness.current` adds
`readiness_stale` once the last pass is older than two intervals. The not-ready gate in
`Runner._checks` reads it before the first Loom call of a turn, so no question is asked
while Loom does not trust the app, acts for a person by attribution where a namespace
is restricted, or holds a broken token. Intake does not wait for readiness: events are
still stored and acknowledged, and their turns are refused with the unavailable
sentence.

Each pass sets the readiness gauges, reporting every check as 0 or 1 so a cleared check
reads 0, logs `readiness_changed` when the failing checks or what they point at change,
and replaces `readiness.status_file` with `{ready, checked_at, interval_s, failures}`.
The chart's probes read that file with the standard library alone. The file holds check
names; the log adds what each points at, a scope, a namespace, a field or a reason. None
holds a token, an email or a person's id.

A warning names something to fix while the replica still answers: a token file's token
ending within `readiness.token_warn_days` (`token_expires_in_days`),
`audience.workspace: public` (`audience_workspace_public`: `public` is the audience of
readers outside the org, so answers in public channels leave out every internal source),
a public conversation `audience.map` lists (`audience_map_public`, with the
conversation's id) and a group with full members of the workspace outside it
(`audience_group_incomplete`, with the group and the count, or `unchecked` once its
latest count failed or none succeeded for two periods and none runs). Each pass sets
`loom.chat_app.readiness_warnings{warning}`, and the warnings are logged once a UTC day
or when they change. Beside the passes, in the background, one replica per
`audience.group_check_s` reads the conversations the map lists, and one counts each
group (see [Audiences and delivery](#audiences-and-delivery)), each its own task so a
long read never delays a count; each pass reads what they stored, so every replica warns
and alerts from the same facts. The owner's alerts for what a pass read are sent in the
background too. Each background task starts again after a pass unless its last run still
runs. Each pass also starts the read of the workspace's directory once it is due. On
stop, the loop waits for the background tasks it cancels, and the process cancels a
directory read in flight.

`serve` first removes the status file, so a file a previous process left in the Pod,
as after a container restart, does not pass the probes before this process's first pass.
It then runs `app.live_checks` and opens the store. On the embedded store a
replica takes an exclusive lock on `<store file>.owner`, held for the process's life; a
second process on the same file reports `embedded_store_taken`, tries again each
interval and opens no event connection. Then it runs a pass, starts the readiness loop,
with `delegation.enabled` binds and serves the consent callback, opens the event
connection and starts the scheduler. The callback stops with the drain, and its requests
in flight get `store.shutdown_grace_s`.

With `telemetry.otlp_endpoint` set, the app exports its metrics over OTLP/HTTP each
`telemetry.export_interval_s`, as `service.namespace` `loom` and `service.name`
`telemetry.service_name`, so Prometheus's OTLP receiver stores them under the job
`loom/<service_name>`.

The image builds from the repository root (`chat_app/Dockerfile`) on the source worker's
pinned base images and runs as uid 10001 on a read-only root filesystem. The chart runs
one replica on the embedded store, replaced by `Recreate`, or two or more on Postgres
under a disruption budget of one; its NetworkPolicy admits no ingress but the consent
callback's port, from the peers `delegation.ingressFrom` names under
`delegation.enabled`, and only the egress the values list
([chart](../../chat_app/chart/README.md)).

## Metrics

The app records its metrics through the OpenTelemetry API, which records nothing until
`metrics.install` sets a meter provider for `telemetry.otlp_endpoint`.

| Metric                                                | Kind      | What it counts                                                                                    |
| ----------------------------------------------------- | --------- | ------------------------------------------------------------------------------------------------- |
| `loom.chat_app.turns{event}`                          | counter   | turns by event: `stored`, `duplicate`, `posted`, `failed`, `requeued`, `lease_lost`               |
| `loom.chat_app.open_turns{state}`                     | gauge     | turns in `stored`, `admitted` and `running`                                                       |
| `loom.chat_app.dead_turns`                            | gauge     | turns in `dead`, each waiting for `chat-app replay`                                               |
| `loom.chat_app.in_flight`                             | gauge     | the answer slots this replica holds                                                               |
| `loom.chat_app.queued`                                | gauge     | open turns whose next pass is due: waiting for a slot or for a replica to pick them               |
| `loom.chat_app.store_lag`                             | gauge     | seconds the oldest due open turn has waited since its next attempt was due                        |
| `loom.chat_app.answers{outcome,reason}`               | counter   | settled turns by outcome and reason                                                               |
| `loom.chat_app.loom_duplicates{reason}`               | counter   | questions Loom refused because another request has the turn key                                   |
| `loom.chat_app.misconfigured_turns{reason}`           | counter   | turns Loom refused as misconfigured: what to alert on                                             |
| `loom.chat_app.refusals{reason}`                      | counter   | turns refused for their conversation, their person or a limit                                     |
| `loom.chat_app.requeued{reason}`                      | counter   | turns Loom had no room for that went back to wait                                                 |
| `loom.chat_app.ready`                                 | gauge     | 1 while every readiness check passes, else 0                                                      |
| `loom.chat_app.not_ready{check}`                      | gauge     | 1 for each check failing at the last pass, 0 for each passing one                                 |
| `loom.chat_app.readiness_failures{check}`             | counter   | readiness failures, one per failing check and pass                                                |
| `loom.chat_app.token_days_left`                       | gauge     | days until the app's token ends, at the last pass                                                 |
| `loom.chat_app.readiness_warnings{warning}`           | gauge     | 1 for each readiness warning active at the last pass, 0 for each cleared one                      |
| `loom.chat_app.audience_group_outside_members{group}` | gauge     | full workspace members outside each audience group, as the answers count them                     |
| `loom.chat_app.audience_map_fallback`                 | counter   | answered turns in a conversation `audience.map` lists, answered under another rule                |
| `loom.chat_app.audience_mismatch`                     | counter   | answers not posted because Loom did not echo the audience or read outside the set                 |
| `loom.chat_app.withheld_notes`                        | counter   | notes telling the asker the audience left out sources they may read                               |
| `loom.chat_app.destination_changed`                   | counter   | answers sent to the asker alone, or not posted, as their conversation changed before the post     |
| `loom.chat_app.first_signal{surface}`                 | histogram | seconds from intake to the question's start mark, by `im_top`, `im_thread`, `public` or `private` |
| `loom.chat_app.stops{source,result}`                  | counter   | Stops by source (`button`, `platform`) and result (`stopped`, `refused`, `ended`)                 |
| `loom.chat_app.progress_updates_dropped`              | counter   | progress updates the platform refused or asked the app to wait for                                |
| `loom.chat_app.unsettled_marks{result}`               | counter   | ended turns the clear sweep tried, by result: `settled`, `retry` or `abandoned`                   |
| `loom.chat_app.history_messages_sent`                 | histogram | history messages each question sent                                                               |
| `loom.chat_app.history_messages_cut`                  | counter   | history messages cut to 20,000 characters                                                         |
| `loom.chat_app.dm_cap`                                | counter   | questions past `threads.dm_message_cap` that got `dm_cap` in place of an answer                   |
| `loom.chat_app.queued_notes`                          | counter   | `queued_note` posts for questions behind the asker's earlier one                                  |
| `loom.chat_app.renderer_omissions{kind}`              | counter   | answers cut to four messages (`answer_cut`), and blocks an adapter cut (`block_cut`)              |
| `loom.chat_app.home_views{result}`                    | counter   | Home views by result: `published`, `refused`, `unavailable` or `failed`                           |
| `loom.chat_app.chart_fallbacks{reason}`               | counter   | charts posted as rows: `off`, `spec`, `series`, `values`, `render`, `timeout` or `upload`         |
| `loom.chat_app.answer_feedback{value}`                | counter   | votes recorded or kept as fallback rows: `correct`, `unsure`, `wrong` or `partly_correct`         |
| `loom.chat_app.deletions{result}`                     | counter   | clicks on an answer's Delete: `deleted`, `refused` or `failed`                                    |

Each settle also logs `turn_settled` with the turn's state, outcome, reason, run id,
request id and `latency_ms`, the time from the question's post to the settle.
A follow-up logs `history` with the turn id, request id, the counts of history items
sent and cut, and whether the thread read stopped before the question (`truncated`), and
`history_used` with what Loom read, left out and cut of them.

## Invariants

- A turn row commits before its event is acknowledged.
- Only the answering pass asks the assistant or posts an answer; a command's reply,
  which asks no model, is the one answer the admission pass may post.
- A command and the Home call only stable Loom ops that read, each made as an answer
  for the asker is, and never show one person's catalogue view to another; the welcome
  calls none.
- No question is asked of Loom before the conversation and the person pass every check,
  and a check that cannot be read refuses or waits; it never admits.
- A post is made only under the poster's lease (`fence`).
- Every post is an inventory entry, sealed by `inventory.render`, or for an answer's
  messages by `inventory.render_parts`.
- An answer is posted only from `Final`, after the stream ended, and links only to the
  hosts of its verified citations and the configured docs and dashboard.
- Loom is asked acting for a person with a verified email in the config's domains, as
  the app for a listed automation or, under `identity.unmapped: service`, naming an
  unmapped person; never both acting for and naming one.
- A requester's turns in one thread are answered in `(posted_at, turn_id)` order.
- A drain never counts an attempt.
- Every signal a turn places is recorded before or as it is placed, and every exit
  clears it, or leaves it recorded for the sweep.
- Only the asker stops a turn, and only the asker or a workspace admin deletes an answer.
- A chart's image plots its values as Loom sent them, one point per row.
- No question reaches Loom while a readiness check fails or the last pass is stale.
- An answer in a conversation other than a direct one is read under an audience no
  wider than its readers, or goes to the asker alone; a fallback only narrows, and an
  answer Loom did not read for the audience sent is never posted. The one setting that
  widens is `audience.public_while_incomplete: keep`: a public conversation is then read
  under its group even while full members are outside it or it is unchecked, and
  readiness warns `audience_group_incomplete` once a count finds someone outside or
  fails. A group's count is used for two periods of `audience.group_check_s`, and past
  them only while the next count runs and none failed.
- One process at a time serves an embedded store: the one holding its owner lock.
- The app imports nothing from `server/` and talks to no ClickHouse.

## Related

- [Assistant design](assistant.md): the chat route, its turn keys and its outcome table.
- [Delegation](delegation.md): a trusted caller acting for a person.
- [Rolling upgrades](rolling-upgrades.md): how two builds share one deployment.
