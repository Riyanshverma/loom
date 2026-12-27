# Assistant design

Loom's native assistant answers namespace questions through bounded model turns and
read-only operations, under the caller's identity. It owns context selection, tool
execution, streaming, cancellation, citations and accounting in the web process.
It does not require a separate chat runtime or a conversation database.

## Surfaces

The dashboard Ask AI panel, `POST /v1/assistant/chat/completions`, `assistant.ask`,
its MCP tool and both SDKs use the same runtime. The chat route accepts OpenAI-shaped
user and assistant messages, with streaming or whole responses. The op accepts a question
and history. Callers provide history; Loom stores no conversation for these interfaces.
A system message, file, tool result or model supplied by a client cannot override the
server's runtime. The namespace header and existing op identity tuple keep their meaning:
they name the answer's home namespace. A request may name more namespaces to read, and
an audience the answer is written for; the answer then reads its
[answer set](answer-sets.md), each namespace only where the asker and the audience may
read it.
The chat route takes the caller's `X-Request-Id` as the answer's request id, as an op
does: 1 to 64 letters, digits, `.`, `_` or `-`, else a fresh UUID. The answer's ledger
row, its log lines and the route's ClickHouse statements carry it, and every response
echoes it: a stream, a whole answer, a refusal and a 401 alike. From a trusted caller acting
as itself, the row is filed under the upstream person `X-Loom-Unmapped-Person` names, as
`user_id` `unmapped:<id>`, on every exit, a marked answer's row (below) included, as an op
call naming no user is. Users → Bots reads it, and a user erasure of `unmapped:<id>`
reaches it ([chat app identity](security.md#chat-app-identity)).

The answer's options are one model, `AskOptions` (`server/assistant/api/models.py`):
`assistant.ask` takes them as its own fields, and the chat route as the body's `loom`
object. `answer_chars` asks for about that many characters: the hint "Write about N
characters." follows the question, before the current time line, after the cached prefix,
with N at most `assistant_max_output_chars`. It is a hint the model is told, never a cut.
`history_budget_chars` lowers the budget the earlier messages are fitted into
([caller history](#caller-history)):

| Option                 | Counts                                                                       | Default                                                   |
| ---------------------- | ---------------------------------------------------------------------------- | --------------------------------------------------------- |
| `answer_chars`         | characters, at least 1                                                       | none: no hint                                             |
| `history_budget_chars` | UTF-8 bytes as the context bound counts them, not characters, at least 1,000 | `assistant_history_share` × `assistant_max_context_bytes` |

A `loom` value that is not an object, an option value the model refuses, or `loom` keys
this build does not read that cannot all be listed (one is not valid UTF-8, or together
they pass the bound on listed names, as the op transport refuses such argument names) is
refused before anything is spent (`option_invalid`, below). Any other `loom` key this
build does not read is named as `loom.<key>` in the answer's `ignored_args`, on
`loom.done` and on the whole response.

### Turn keys

A client that may send the same question twice, such as a bot that receives an event more
than once, names the question with `turn_key` (`loom.turn_key` on the chat route): 1 to
128 letters, digits, `.`, `_`, `:` or `-`, else a 422 `VALIDATION_FAILED` with reason
`turn_key_invalid`, before the claim reads or writes anything. A key that is not a string
is refused as any option of the wrong type is: `option_invalid` on the chat route, and
the op's input validation on `assistant.ask`. While an answer with the key runs, and for
`assistant_turn_key_window_s` (default 1 hour, at most 24 hours) after it completes, a
request with the same key is refused with a 409 `ANSWER_ALREADY_STARTED`, reason
`running` or `completed`, and the first answer's `run_id`, before any header, event or
spend. The client uses that answer instead of a second one. On every replica the claim is
the same, so a repeat that reaches another replica is refused too
(`server/assistant/app/turn_keys.py`):

1. The key is scoped by the org, the token's subject, the acting party (the bot of a
   delegation token, or the operator of an impersonation) and the user the token pins,
   so another caller's same key runs its own answer. The scoped key is a hash: no row
   holds the key as sent.
2. A running answer holds the lease `assistant-turn:<scoped key>` in the deployment's
   lease store, renewed while it runs and freed at its 60 s TTL when its replica stops.
   Only the run id part of the holder reaches a client.
3. A completed answer leaves a marker in `loom.idempotency`, under the same scoped key,
   that holds its run id and expires after the window. A streamed answer's is written,
   acknowledged, before `loom.citations`. A whole answer reaches its client only once its
   response passed the request's required steps, so its marker is written once the
   response was delivered, and the answer keeps its answer slot until then: a process
   holds no more renewed turn-key leases than it runs answers. A repeat sent as soon as
   that response arrives can still be refused `running`, with the same run id, until the
   marker lands. The marker is written past the request's write deadline too, since an
   answer's own deadline counts from its start
   ([the write deadline](failure-and-recovery.md#the-write-deadline)). It is read with
   sequential consistency, so a repeat on another replica sees it inside the replication
   lag. Under the Postgres memory authority the marker is a sealed row of the same table.
4. The marker is read as the lease is taken, and read again once it is held: a marker
   written between the two refuses `completed` and frees the lease. A take that finds
   the lease held reads the marker again too, as the holder may have completed since; a
   holder that released before the lease store could name it left the key free, and the
   take is tried once more.

An answer that fails, is refused after its claim, whose client leaves, or whose whole
response is withheld frees the key and writes no marker, so a retry runs. An MCP batch
that answers the call with an error in its result's place, inside a 200, withholds it
too. A claim store that cannot answer does not block the answer: it runs unchecked, its
completion's `turn_key_checked` is false, its ledger row's facts say `turn_key_state:
unchecked`, and `loom.assistant.turn_key_unchecked` counts it. A client that reads
`turn_key_checked` as anything but true keeps its own dedupe. A build that does not read
`turn_key` names it in `ignored_args` on the op, and `loom.turn_key` there on the chat
route (a build before chat-route options ignores `loom`), and answers without
`turn_key_checked`. No migration adds the marker: it uses the existing idempotency layout
in both stores, and the org, namespace and user erasure steps delete it with every
idempotency row of the org; an erased marker lets a retry run.

A stream may open with `{"mirrored": true}`, then interleaves `loom.step` (live answers
only), `loom.context`, `loom.tool`, `loom.wrap_up` ([wrap-up](#wrap-up)), `loom.model`,
the text's chunks and, on a request that asks for the correction turn,
`loom.text_retry` ([the correction turn](#the-correction-turn)), then sends
`loom.text_done`, one `loom.chart` per chart ([charts](#charts)), `loom.citations`,
`loom.done` ([how an answer ran](#how-an-answer-ran)) and `[DONE]`; an `error` event can
end it at any point. The Python, TypeScript, Rust and Go SDKs skip a
`loom.*` event they do not know.
`tests/unit/test_assistant_contract.py` pins the wire shape of the op and the chat
route in [`tests/unit/snapshots/assistant_contract.json`](../../tests/unit/snapshots/assistant_contract.json):
the op's input and output schemas, the request fields and headers the route reads, the
event order, the error fields, one stream per outcome, one of a correction turn and the
outcomes table.
`assistant.ask`, `assistant.feedback.submit` and the chat route are
[stable at contract 1](../reference/operations.md#stable-contracts): the route's body, its
whole answer, the `{"mirrored": true}` head frame and its `loom.step`, `loom.text_retry`,
`loom.text_done`, `loom.chart`, `loom.citations` and `loom.done` events are pinned
(`server/assistant/api/models_chat.py`), and the route builds its whole answer and the
head frame through those models. A unit test holds the two snapshots to the same
`assistant.ask`, and each example stream's events to the pinned event models.

```mermaid
flowchart LR
    Caller["dashboard / SDK / HTTP / MCP"] --> Runtime["native assistant"]
    Runtime --> Context["bounded host context"]
    Runtime --> Model["explicit streaming provider"]
    Model --> Runtime
    Context --> Transport["authenticated MCP transport"]
    Runtime --> Transport
    Transport --> Operations["read-only registry operations"]
    Operations --> Evidence["answer-owned receipts"]
    Evidence --> Publication["citation and accounting checks"]
```

## Each caller's own identity

Admission checks the caller's viewer role, narrowed reads, expiry, org model-call
switch, namespace budget share and concurrency. Org-wide callers and answer tokens
or their descendants cannot start an answer. A viewer token is delegated from the
asker's own subject, for the answer's set and lifetime, ending with the caller's
session or revocation. No global service account authorizes a tool call. Either
answer token, delegated or minted with auth off, carries the answer's traffic class, so
its tool calls run in the class the answer was classed in.

With auth off, a request without a token asks as the server's single user, in the
org it names (the chat route's is the sign-up org). The user has no token to delegate
from, so the answer's token is minted for it with the same role, set and lifetime,
and a tool call still cannot write. Admission gates that token, not the
user: the user reaches every namespace without a token, but the answer's tool calls
present one, which a restricted namespace or a collection admits only where the user
holds a grant. An ask is admitted where its answer can read, and refused before any
model spend elsewhere. A request that presents a token keeps the delegated path. In
open mode MCP serves a request whose bearer fails verification as one with no token,
but it refuses a bearer it cannot check yet, and an answer token or one delegated from
one: served with no token, a tool call would read any namespace it names.

The active mirrored-source registrations of every namespace of the answer's set mark the
answer before budget, context or model work; an answer under a narrowed audience reads
no mirror and is never marked. Marked responses send the marker first and use private
accounting. The delegated token retains session protection and the answer's fixed
mirror-admission bit. Current source ACLs still decide each returned item. A source
becoming active later cannot widen an unmarked answer. Unknown admission refuses.

Every native tool request goes through `/mcp?toolset=assistant` in process, in a
child task with the answer's bearer and run id. It passes token verification,
revocation, namespace and row-reach checks, role gates, idempotency and operation
accounting. The existing assistant roster and forced arguments prevent writes,
reinforcement, arbitrary run ids and recursive assistant calls. An answer offers the
model one of two fixed rosters of read operations, whatever its question: `ROSTER` in
`server/assistant/domain/context.py` (20 operations), or in [corpus mode](#corpus-mode)
`ROSTER` in `server/assistant/domain/corpus.py` (12 operations), each with the SQL tool
only where each statement runs as its own database user. Each comes with a bounded
schema, without provider overrides, and with one sentence on what the tool does that
names no other tool, since a deployment may not offer that other tool.
Tool results and history are untrusted data and confer no authority. The roster is
fixed before any tool result exists, and no tool on it takes an address argument
(`operation`, `spec`, `endpoint`, `url`). A model call to a tool outside it, one with an
address argument, one naming an org or namespace other than the answer's own, or one
with an input the tool's schema does not offer, ends the answer with
`tool_outside_plan`, and nothing is sent for it
([injected instructions](security.md#injected-instructions-and-the-red-team-gate)).
An answer that goes beyond its asker hands its model no result holding an item its
audience may not read: such a result is withheld whole and counted in the answer's
coverage under `withheld.audience`
([sinks for shared destinations](security.md#sinks-for-shared-destinations)).

### Support

Citations are checked against structured results actually delivered during this answer,
not an eventually consistent analytics read. A memory citation needs its exact key and
version; a code citation needs a returned path and line span; a document citation needs
a returned source and section; a help citation requires text from `help.get` for the
page or section. An outline from a truncated or continuation read supplies no evidence
for unread sections.
A SQL block must match the statement a successful `insights.query` returned or a
`knowledge.query` plan ran ([citing a document-set statement](#citing-a-document-set-statement)).
A citation no receipt verifies can get the answer one
[correction turn](#the-correction-turn); one still unverified after it does not withhold
the answer: it ends with that citation
marked `verified: false` and the reason, as the whole answer and `assistant.ask` return it
and as the stream's last event sends it, and the answer's support is `unsupported` unless
another citation verified. An operation or setting name the build neither serves nor
documents is listed in `unknown_names` and makes the answer `unsupported`, unless a result
of one of the answer's own reads that answered holds it verbatim: in the same case, not
inside a longer name (`mycontext.go` holds no `context.go`), so a file or setting name a
document writes can be quoted (`names.quoted` in `server/assistant/domain/names.py`). A
refused call, a repeat and the caller's history are no read, so none of them makes a name
known. Neither does a read that found nothing, by the rule support reads its calls with
(`found` false, an empty found list or an abstention): a fetch that missed echoes the
`source_uri` it was sent, and a code search that abstains names the identifier it was
sent in its reason. Nor does an item of a read of several that found nothing (`found`
false, or null when left unread), nor a field that echoes the call rather than what it
read: `applied` and `cut` at any depth of a result (each section of a `search.query`
result carries its own, whose next call repeats the query), the `statement`, `columns`
and `doc_sets` of `insights.query` (ClickHouse names an unnamed column by its expression)
and the `columns` and `receipt` of `knowledge.query` (`server/assistant/app/citations.py`).
A returned row does, even one that holds a literal the statement selected: a row is what
the read returned, and the answer's step shows the statement that selected it. Arbitrary result
text cannot supply source identifiers for verification. A verified citation proves that
evidence was returned, not that every sentence is entailed by it. Each citation check
records whether that source was returned to this answer. Support for an uncited answer
derives from its tool receipts, except an abstention's, which is `none` whatever its calls
found: an answer that holds either "Nothing stored in Loom answers this." or "The
indexed sources do not answer this." (`server/assistant/domain/support.py`). The corpus
block asks a corpus answer to name the sources it searched and end with the second; the
check looks for the sentence alone, anywhere in the text, in any case, with or without
its period or Markdown emphasis.

On a route that sends search results (`anthropic`), each document a `knowledge.search`,
a `search.query` (its `knowledge` hits) or a `knowledge.get` read returned with text
goes to the model as a search-result block with native citations enabled, its text split
into blocks of about 300 to 2,000 characters that join back to it exactly, and the rest
of the result follows as a text block with each sent document's text replaced by its
index. A document whose citation would not parse back to its address and section keeps
its text in that block. Each citation span the provider returns names a result of the
request by its index, a block range and the text it quotes (a request sent with
[provider-side clearing](#provider-side-clearing) on matches the result as that section
says). Loom checks the span against that result before the answer shows it: the address
must be the result's, the range inside it, and the quoted text in those blocks once
markup, runs of whitespace and case are folded away. The answer text carries no string
of the provider's: where a span cites, Loom writes the result's own document citation,
built from the read, which the receipt check verifies as any other. A span that holds
gives that citation the read text of the blocks it cites as `snippet` and, on one line
and cut to 600 characters, as `quote`, never the provider's quote, which only has to
match once folded. The span is the citation's quote: `require_quotes` asks its marker for
none, and `loom.assistant.quote_checks` counts the span as `found`, or as `not_found`
when it fails.
One that fails marks that citation unverified with the reason
`the cited text is not in what this answer read`, and one that names no result of the
request adds an unverified `[doc:]` citation; either leaves the answer `unsupported`
unless another citation verified, as an unread citation does. A malformed citation, one
of another type, or more than 64 in one model turn fail the answer with `model_failed`.
Spans and their quoted text live only in the answer: they never reach the ledger, a log
or a table.

History is never evidence. Text that only the caller's history holds is never a verified
citation and never counted as support: the checks read this answer's own receipts, and
its reads run under the answer's token against what the namespace holds now. This holds
when the text was erased since it was first answered. An answer that repeats a citation
from an earlier turn without reading its source has that citation marked unverified and
is `unsupported`. Loom does not
compare an answer's text with erased content, so a model can repeat words its caller
sent it, and such an answer carries no verified citation for them
(`tests/unit/test_native_assistant.py::test_text_only_in_history_is_never_a_verified_citation_or_counted_as_support`,
`tests/integration/test_assistant_history.py::test_an_erased_fact_sent_back_as_history_is_in_no_answer_or_step`).

### Caller history

The caller's earlier messages reach the model fitted, labelled and fenced
(`server/assistant/domain/fitting.py`). A history longer than the context bound is never
refused for its size: it is fitted into the smaller of `history_budget_chars` and
`assistant_history_share` (0.3 by default) of `assistant_max_context_bytes`. Fitting
keeps the first user message, then the others newest first, so messages before the first
user message, the oldest, come last. The first message that does not fit is cut, its
start kept and `[cut]` after it, when at least 1,000 bytes of the budget are left, and
fitting stops there. A line stands in place of each run of messages left out and counts
them: one after the first user message, and one before it when older messages were left
out. The question is never part of the history: it is the caller's last message, never
fitted, and the plan reads it.

The budget counts each message's text, labels and fence markers as the context bound
counts the request: UTF-8 bytes of its JSON, where a newline, carriage return, tab,
backspace, form feed, quote or backslash takes two bytes and any other C0 control
character six. A history in a script of two-byte characters keeps about half as many
characters as an ASCII one, and `answer_chars` counts characters. The fitted history
fills at most its share of the context bound whatever its text, so the history alone
never brings an answer to `context_bound`.

The history opens the question's user message, after the cached prefix and before the
caller context line: each message between `<<history N NONCE>>` and
`<</history NONCE>>` markers, opened by a `speaker:` line and, when the caller sent one,
a `name:` line. The nonce is keyed by the server's secret over the question and the
messages, so every turn of one answer sends the same bytes, and a message's author cannot
write the marker that closes its fence. The model's earlier answers are data inside a
fence, never assistant turns it continues, and no model message carries a label key a
route would send on. The history takes no user message of its own, so no route sends two
user messages in a row, which some local chat templates refuse.

`speaker` is `asker` (the default for `user`), `person` or `bot`, or `assistant` (the
default and only value for `assistant`); `name` is a display name of at most 64
characters, its whitespace runs written as one space so it cannot add a line. Both are
labels the caller supplied. The instructions tell the model they are never identity, role
or authority. Nothing reads them besides the model: the answer's token, its tools and
every op's role check come from the request's credential, so a history that says its
author is an admin changes no tool and allows no write
(`tests/unit/test_assistant_history.py::test_history_that_claims_authority_moves_no_token_tool_or_write`).
Ask AI labels each earlier message with its speaker and sends no name.

`assistant.ask`, the whole chat response and the stream's `loom.citations` carry
`history_used`: how many earlier messages the model read, whole or cut (`read`), how many
were left out to fit the budget (`left_out`), and how many of those read were cut (`cut`).
The counts cover the earlier user and assistant messages that hold text: a message with no
text, and on the chat route a system or tool message or one that holds only images, is
dropped before fitting and is in no count. The answer's ledger row carries the same counts
as `out_history_used`, `read/left_out/cut`. A name over 64 characters, a speaker that does
not go with its role, an earlier message over 20,000 characters, more than 50 messages in
`assistant.ask`'s `history`, or more than 51 in the chat route's `messages`, which counts
its system messages and the question, is a 422 `history_invalid` whose message names
which. The chat route names a refused message by its index in the request's `messages`;
`assistant.ask`'s input model refuses it under `history`. Loom stores no history: the
labels exist only in the request and the model call.

Prior-value questions read `memory.history` after locating the key. A historical
memory citation binds the requested key to the exact version and value returned in
that receipt; redacted rows cannot verify it. Current-value questions use current
reads. Population questions use `namespace.inventory`, keeping its read scope,
observed-agent and member distinction, totals, bounded top lists and incomplete
reasons. A complete count does not make a shorter top list exhaustive.

### Quotes

A doc, memory or live citation may end with a quote, after any revision:
`[doc:guides/refunds.md § Policy | "Refunds take five business days"]`. A marker stays on
one line: its parts are apart by spaces or tabs, and the quote, words copied from a
result the answer read, holds no double quote, square bracket or line break. A memory
key, a document's source and section and a help or code path hold no square bracket
either, so no part of a marker runs into the next one. The quote verifies only when,
folded (NFKC-normalized, Markdown and HTML markup removed, each run of whitespace one
space, casefolded), it is 20 to 600 characters long and part of the folded text of an
item that verifies the citation: the text fields and memory value of the hit, row or read
that names its source and section (a read of an earlier revision, the passages it
returned), or the rows of the one live call it names and of the page reads of its stored
result, which carry its marker: a csv call's text as it is, and an object or table row's
cells, then a table's constants, each joined by spaces. The model reads a tool result as
JSON, and a search result's text, on a provider that takes search results, as it is, so a
quote is compared as written and, when it reads as the body of a JSON string, as the text
it encodes (a line break it copied as `\n` is a line break); either form verifies. The
first such item holding the quote gives the citation its fields, and a quote held only by
a hit of another source or section verifies nothing. A quote over 2,000 characters is no
quote: its marker is then no citation, or one of a source the answer did not read.
`quote` on the citation is the quote as written; a citation a provider citation span
verified carries the read text the span cites instead ([support](#support)). Each check
ends with one reason:

| Reason                                                                | When                                                           |
| --------------------------------------------------------------------- | -------------------------------------------------------------- |
| `this answer did not read this source`                                | No receipt names the source.                                   |
| `the source was read, but no result returned this section`            | A receipt names the document, none of its results the section. |
| `the quote is not in the text this answer read`                       | No item that verifies the citation holds the quote.            |
| `a quote must be 20 to 600 characters`                                | The folded quote is shorter or longer.                         |
| `this answer requires a quote on every doc, memory and live citation` | `require_quotes` is on and the citation carries no quote.      |

`require_quotes` (an `assistant.ask` field and the chat route's `loom.require_quotes`;
false by default) makes a doc, memory or live citation without a quote fail its check,
and adds one sentence saying so to the question's message, after the question and any
length hint, so the system block the provider caches stays the same for every answer. An
answer whose final text, after any correction turn, still holds an unverified doc,
memory or live citation is then refused: `ASSISTANT_UPSTREAM_FAILED`,
`unverified_citation`. Help, code and sql citations take no quote and keep their own
rules under either value. `loom.assistant.quote_checks` counts
each check of a quote by result, and each citation `require_quotes` failed for carrying
none ([telemetry](../features/observability/telemetry.md)). Quotes leave only in the
answer: no ledger row, log line or table holds them. The [outbound
screen](security.md#outbound-screen) reads a citation's quote with its other text, and
over MCP the quote is fenced as data whatever the class
([provenance](../features/provenance.md#copied-text-reaching-a-model)).

### The correction turn

When the check of an answer's final text finds a citation that failed or a name the
build neither serves nor documents, the answer gets one correction turn if the request
allows it and the answer has room for the turn. `assistant.ask` runs it unless the
request sets `citation_retry` to false. The chat route runs it only when the request sets
`loom.citation_retry` to true: a client of its stream skips a `loom.*` event it does not
know, so one written before `loom.text_retry` would show the voided text joined to the
corrected one. Ask AI, which clears the streamed text on `loom.text_retry`, and the chat
app, which posts nothing before the answer ends, set it.
Room means a model turn left under `assistant_max_steps`, a request with the voided text
and the message within the token, context and cost bounds, and time before the answer's
deadline for a turn as long as the one that wrote the text. The stream sends
`loom.text_retry`, which voids the text streamed so far, and the model gets its text back
with one message listing each failed citation and each unknown name with its fixed
reason, at most 20 items, each on one line. A failed citation is the model's own text,
which can copy what a read returned (a quote, a section, a memory key), so it is put on
one line, cut to 300 characters and fenced as data there; an unknown name has the shape
of an operation or setting name. When two
model turns and a tool call are left and the answer has not wrapped up, it invites the
model to read what it has not read yet and says a repeated read is refused; otherwise it
asks for the answer from what the model has read. The correction turn is never asked to
wrap up, as its room was checked. It counts against the step, tool, token and cost
budgets as any turn does.

A correction turn that cannot finish ends the answer with its first text. That covers a
turn that asks to read with no turn left to write in or for more tool calls than are
left, or for a call the tools' checks would not send (a repeat of a read the answer
already ran, a call after the answer wrapped up, a live request refused before it is
sent), or for a chart declaration, as the turn reads to fix a citation and draws nothing,
each judged before any of its reads runs, and a turn whose reads leave the next request
no room. It also covers a turn the answer would refuse for what the model wrote or a tool
returned: text beside its tool requests, an empty or cut turn, a tool it was not offered,
malformed arguments, a namespace outside the answer's set, a model stream that fails once
it began (an error or malformed frame, a broken connection, or no usage at its end), a
model provider that fails the request (a 5xx status, a timeout or a rate limit) or cannot
be reached, a local model server that does not answer, or a read that fails. The stream
then sends `loom.text_retry` again, which voids whatever the correction turn streamed,
and the first text, whose citations stay marked. The first text keeps the check it had:
its citations, its support and the answer's record read only the reads that check saw,
never one the correction turn ran. A read the operation refuses as the model can correct
is shown to the model, as in any turn, and the turn goes on. A bound the turn meets
anyway (a step, tool-call, token, context, cost, output or result bound), the answer's
deadline, a model provider that refuses the request itself (another 4xx status), a read
refused for its rate or for the caller's access, and a refusal of the org's model calls
or spend still refuse the answer, as they would any turn. Otherwise the corrected text
streams, and the answer's text (the whole response, `assistant.ask`'s `answer`, the SDKs'
answers and Ask AI's) holds only that text. There is one correction turn at most, and its
check is final. Its log line carries the run id, the failure names and how many names
were unknown, never a citation's text. The answer's ledger row carries
`out_correction_turns` (`1` when it ran one, else `0`), `out_correction_ended`, why a
correction turn ended on the first text (the reason it would have refused the answer
with, such as `tool_outside_plan`, `namespace_not_in_set` or `model_failed`, or
`cannot_finish`; absent when the answer ran none or kept the corrected text), and
`out_quote_checks`, each result its quote checks ended in over both texts and how often
(`found:1,not_found:1`; absent when it checked no quote), never a quote.

A streamed answer with a correction turn sends its text, `loom.text_retry`, the corrected
text (or `loom.text_retry` again and the first text), `loom.text_done`, `loom.citations`,
`loom.done` and `[DONE]`. A client clears the text it has shown or buffered on each
`loom.text_retry`. A client that buffers and posts after `loom.citations` then posts one
text.

### Citation fields

A verified citation carries the display and evidence fields of the item its read
returned, copied from that receipt alone and never from the citation's text. A field the
item lacks is `""`, empty or false, and an unverified or help citation carries none. The
stream's `loom.citations` event, the whole chat response and `assistant.ask` carry the
same fields.

| Field                       | What it holds                                                                                                |
| --------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `title`, `link`             | The item's title, and its https link (`""` for none).                                                        |
| `modified_at`, `created_at` | When it last changed (for a decision, its `said_at`) and was created at its source, ISO UTC.                 |
| `date`, `date_kind`         | The modified date, else the created one, and which one it is.                                                |
| `synced_at`                 | When its source last confirmed the copy current.                                                             |
| `source`, `source_kind`     | The source that wrote the copy, and its kind.                                                                |
| `discussion`, `topic`       | `chat` or `meeting` for a discussion, and its topic, if any.                                                 |
| `status`                    | Its lifecycle status, as its read served it.                                                                 |
| `authority`                 | How far readers may rely on its source, as graded.                                                           |
| `complete`                  | Whether the read covered the item whole.                                                                     |
| `origin`                    | Where the passage sits in the item: the hit's locator.                                                       |
| `namespace`                 | The namespace the read found it in.                                                                          |
| `tags`                      | Its tags, at most 20.                                                                                        |
| `snippet`                   | The cited passage, else its start, at most 200 characters.                                                   |
| `sql_digest`                | For an `insights.query` statement: its digest.                                                               |
| `doc_sets`                  | For an `insights.query` statement: each document set it read.                                                |
| `operation`                 | For `live`: the operation or composite part, also its `ref`; `""` for ad hoc SQL, whose `ref` is its source. |
| `operation_title`           | For `live`: its title, when the answer offered it; else `""`.                                                |
| `parameter_digest`          | For `live`: the digest of the operation and its parameters, of the ad hoc statement, or the composite's.     |
| `fetched_at`, `row_count`   | For `live`: when read, and how many rows the reply carried.                                                  |
| `decision`                  | For a decision: its quote and line ([decision citations](#decision-citations)).                              |

A live citation of a composite read's part names it `<namespace>/composite/<name>#<part>`
as its `operation`, and its `parameter_digest` is the composite's approved digest, which
covers no parameters, so two calls of the composite with different parameters carry the
same one ([composite reads](#composite-reads-as-evidence)).

A `sql` citation's `doc_sets` pairs each set its call sent with the set the answer
reported, by name, in name order. Each entry has the set's `name` and every filter as the
op applied it, as the set's comment line in the statement names it (blank tags dropped,
each prefix stripped and named once), each empty or false when not sent: `predicate` (its
`contains`), `contains_whole`, `query`, `match`, `tags`, `tags_every`, `prefix` (its
`uri_prefix`), `sources`, `kinds` and `window` (its `since`, `until` and `date`, or null
when it sent neither bound). From the answer it has `documents`, `truncated` and `cut`
(the cut's reason).

A citation of a discussion takes `discussion` and `topic`, such as a channel, from the
hit's `discussion` block, so a client can show a chat citation as a conversation rather
than a document. A server one release behind sends neither, and such a citation reads as
a document.

A document citation whose read carried no title, link or date, such as a
`knowledge.grep` line, takes them from the document's live row, in one read per answer.
The row also says whether the document is a discussion, but names no topic.
That read runs only at addresses a verified receipt named and only in the answer's
namespace, which is never a mirror's, so no mirror row is read. A failed read leaves the
fields the receipt gave and notes the degradation; the citation stays verified. Nothing
is stored: the snippet and tags leave only in the response, never on the ledger.

#### Decision citations

A memory citation that matched a decision carries `decision`; every other citation
carries null. A decision is a read that names its `origin`: a `memory.get` row, a
`memory.search` hit or a memory hit of `search.query`. A `memory.history` row names
none, so a citation only such rows hold carries no `decision`. The fields are read off
every read the answer made that holds the cited version
(`server/assistant/domain/decision_citations.py`), each empty where none carried it:

- `origin`: meeting, chat, document or recorded.
- `source_title`: the title of the source the quote is from, from the first
  `search.query` hit that names one.
- `speaker`, `said_at` and `offset_ms`: the decision's quote's, with `recording_file`
  for a meeting recorded in several files. A `search.query` hit serves no file count, so
  a quote only such a hit gives reads 0 for the first file. With no quote time,
  `said_at` is the row's `valid_at`: when the decision was made.
- `decision_maker` and `owner`, each with its basis (`decision_maker_basis`,
  `owner_basis`: `stated`, `field`, `asserted`, `reviewed`, or `self` for a decision
  maker) and whether it resolved to a person the reader can read
  (`decision_maker_resolved`, `owner_resolved`, from the row's `*_address`). Only a
  `memory.get` row names them.
- `version`: the memory version, as a decimal string.
- `line`: the one line every client shows.

The reads serve the quote unevenly. A `memory.get` row serves it whole, with how
precisely its time is known (`time_precision`). A `search.query` hit serves where it was
said (speaker, said time, offset, link and its source's title) without the quoted words
or `time_precision`. A `memory.search` hit serves no quote. So the quote's fields come
from the read whose quote is fullest, the first of equals: a `memory.get` row wins over
the planned search that found the decision before it.

The citation's `title` is then the decision's `source_title`, its `link` the quote's
link, and its `modified_at`, and so its `date`, the decision's `said_at`. Only a link the
read names a recording (`link_kind: "recording"`), for a turn whose start the read says
is known (`time_precision: "turn"`) in a meeting recorded as one file, opens at the
quote's offset, through a `#t=<seconds>` media fragment; a `search.query` hit's link
opens the recording at its start.

The line reads:

```text
Decision, meeting: Weekly planning, said by "Ana Diaz" on 4 Mar 2026 (at 12:34); decided by Ana Diaz; owner "Bo Chen" (unconfirmed)
```

A part the reads did not give is left out with its words. The speaker shows as the
source labels them, in double quotes, since no read says which person a speaker is. A
decision maker or owner shows in double quotes unless it resolved to a person, and with
`(unconfirmed)` when its basis is `field` or `asserted`: a lead no person confirmed.

The `speaker`, `decision_maker`, `owner` and `source_title` fields hold their text on one
line. The line folds each to NFKC and turns every double quote look-alike, every run of
single quote marks, every semicolon and every combining mark on no letter into a space,
so a name cannot close its quotes, and neither a name nor a title can open quotes or a
part of its own, such as `; decided by`; the exact sets are in
`server/assistant/domain/decision_citations.py`. A single quote alone stays, as in
O'Brien, and the line cuts each to 80 characters.

The instructions tell the model which read carries what of a decision's quote, to cite
the version whose quote it states, to name a decision maker or owner only as a
`memory.get` row gives them, marked unconfirmed when the basis is `field` or `asserted`,
and never to infer either. The server builds the line once, so a client shows it and
never composes one.

Over MCP, the fields a citation copies of the item it matched (`title`, `snippet`,
`topic`, `tags`, `origin` and `quote`) and its decision's `source_title`, `speaker`,
`decision_maker`, `owner` and `line` are fenced as data whatever the class
([provenance](../features/provenance.md#copied-text-reaching-a-model)): the citation names
no class of the item or of the row it read the people from, and a decision's title and
speaker are its source document's words. That covers a document's title taken from its
live row when the read carried none, a decision's statement, which is the `snippet` when
a memory read's row is the item, and the read text a provider citation span cites, which
is the `quote` of the citation it verified. A decision's `line` is fenced whole, the
origin and date Loom writes into it included. A help or sql citation copies no item's
text and is not fenced over MCP, nor is a live one but for its quote, words of the rows
it names. A live citation's `operation_title` is the title an admin wrote in
the live source's approved spec, text written in Loom rather than copied from outside it;
the assistant lists the same titles in its system block in a `data` fence
(`context.LIVE_HEADING`), since that block is otherwise its instructions, and a title there
must not read as one. A sql citation's `doc_sets[].tags` are the tags the answer's own call
filtered on. Over HTTP they are served as built.

### Citing a document-set statement

An answer cites a SQL result as a fenced `sql` block. A statement that reads document sets
([document sets](../reference/sql-surface.md#document-sets)) runs as the SQL headed by one
comment line per set, which `insights.query` returns as `statement`, with `sql_digest`, its
digest. The same SQL run with different sets returns different statements and digests, so
the instruction and the tool's description tell the model to cite the returned statement,
comment lines included, or the SQL it sent when the result returns none (a call with no
set). A `sql` citation binds to one call that ran (`_sql_match` in
`server/assistant/app/evidence.py`). A call the tool refused, such as for a reply past
its budget, read nothing and binds no citation: the SQL it sent binds to a retry of it
that ran, such as one with a lower `limit`, and is unread when none did. Among the calls
that ran:

1. A block whose text is a statement a call returned binds to that call, so each of two
   runs of one SQL with different sets verifies against its own receipt, with its own
   `sql_digest` and `doc_sets`.
2. Otherwise a block whose text is the SQL a call sent binds only when every call that
   sent it ran the same statement: one run, or runs with the same sets. When the runs'
   sets differ, the citation is unverified, never bound to the first or the last run,
   and its reason says the SQL ran more than once with different document sets and to
   cite the statement the result returned.

A facet count cites the same way. A `knowledge.query` result returns the statement its
plan compiled to as `receipt.sql`, and a block whose text is it binds to that call under
rule 1. That statement writes every value as a parameter (`{fq0:String}`): the org and
namespace, each facet field it reads, each filter value and the row limit, which the
result returns as `receipt.params`. Runs of one plan shape with different values return the
same text, so the block binds only when every call that returned it ran with the same
parameters. Otherwise it is unverified, bound to no run, and its reason says the
statement ran more than once with different parameters. A plan sends no SQL, so rule 2
never binds one, and a result whose statement could not be read binds no block. Its
citation's `sql_digest` is '' and its `doc_sets` empty: the result returns no digest, and
a plan reads no document set. The step of a facet count shows that statement too.

Texts compare exactly once their outer whitespace is stripped: a statement with a comment
line reordered or rewritten, or with only some of its comment lines dropped, matches no
call, since two runs with different sets differ only there. One with every comment line
dropped is the SQL the call sent, under rule 2. A text no call returned or sent is
unverified as unread. The check reads only the answer's own receipts, in process, and runs
no statement. The assistant reads `statement`, `sql_digest`, `columns`, `rows` and
`truncated` from an `insights.query` result and `rows`, `truncated`, `receipt.sql` and
`receipt.params` from a `knowledge.query` result, and both ops keep those fields' names
and meaning (`tests/unit/test_insights_query_fields.py`). Ask AI shows each statement
under its step ([steps](#steps)) and has no control that runs `insights.query`: the op
stays out of the dashboard (`server/operations/dashboard.py`).

### What an answer searched

Every answer, an abstention included, reports what its searches covered. The stream's
`loom.citations` event, the whole chat response and `assistant.ask` carry both fields
(`server/assistant/domain/searched.py`), computed from the receipts of the calls the
server accepted, never from the answer's text:

- `searched`: one entry per distinct set of filters among the answer's document searches
  (`knowledge.search`, `knowledge.grep` and, in corpus mode, `search.query`), in the
  order they first ran, each search named by the filters its op takes. A `search.query`
  whose `sections` leave `knowledge` out reads no document and adds no entry. An entry
  is the sources the search named, joined by ", ", else `all sources`, then its other
  filters in one pair of parentheses: each
  kind, each tag, each path prefix after `under`, and the date window by the date it
  compares, as UTC days, such as `team-wiki (kind wiki; created since 2026-01-01)`; a
  `date` without a window compares nothing and is not named. A list's values are named
  once each, in sorted order. An answer that searched source `a` and then every source
  reports `["a", "all sources"]`. A search's source filter matches the caller's readable
  sources by name and refuses any other as `unknown_source`, a refusal the model reads
  with the readable sources nearest the name. A refused search leaves no receipt, so a
  source the caller cannot read is never named. A page of a search's hits (a `page` that
  is not blank) runs no search and resolves no source, so it adds no entry, whatever
  filters it carries.
- `coverage`: the union of the coverage blocks the answer's `memory.search`,
  `knowledge.search`, `search.query`, `insights.query` and `live.query` calls returned, in
  the summary view, with the legs the answer adds itself
  ([live operations](#live-operations)), or null when it holds none. A leg takes the entry
  that falls furthest short of a whole read, with its reason, the hits summed and the
  longest time; a skip the request narrowed falls short of nothing. The namespaces a leg
  names are those its reason concerns, so only entries of the same state and reason join
  theirs. A source takes its worst state, its earliest sync and its largest lag bound. A
  source name is unique only in its namespace, so a block that reads several namespaces
  can list one name more than once: the name keeps as many entries as the block that lists
  it most often, each block's worst joined with the worst held. Withheld and trimmed
  counts take each reason's largest count, never the sum, as two searches can withhold the
  same item. The counts a block's summary view keeps in place of names, `sources_current`,
  `sources_more`, `source_notes_more` and a leg's `namespaces_more`, take the largest
  count among the blocks, as the names are gone, so `sources_current` can overstate: a
  source one block counts as current and another lists as behind is both counted and
  listed. A source to connect is noted once, and the union is incomplete when any block
  was.

The answer's ledger row, the op's and the chat route's alike, carries
`out_searched_count`, `out_coverage_complete` and `out_coverage_legs`
(`server/assistant/app/ledger_facts.py`); the last holds each leg as
`leg=state[:reason]`, as a search's own row does. They are counts and states: no source
name or filter reaches the ledger. A failed answer's row counts the searches it made
before it failed. The same row carries `out_cache_read_tokens` and
`out_cache_write_tokens`, the prompt tokens its model turns read from the provider's
cache and wrote to it, both lifetimes summed ([Prompt caching](#prompt-caching)), and
`out_catalogue_read`, `out_corpus_mode` and `out_planned_ops`, whether the answer read
its catalogue, whether it ran in [corpus mode](#corpus-mode) and the ops of its host
plan, and `out_live_calls` and `out_live_outcomes`, how many calls its live requests sent
and each way one ended and how often (`ok:1,rate_limited:1`; a whole request refused for
load is one `rate_limited_call` or `unavailable_call`), never a row, a parameter or an
operation. The row of an answer that ended carries its completion's `out_cost_status` and
`out_outcome` too. A mirrored answer's row is marked and keeps none of them
(`event_args.marked_request_args`).

### What an abstention lists

An answer whose support is `none`, an abstention, lists what it searched and each leg of
its coverage it did not search, in every client that shows it:

- `Searched: ` and the `searched` entries joined with `; `, since an entry joins its
  sources with commas (its filters, in parentheses, it joins with `; `); no line when the
  answer searched nothing, as a greeting does.
- One `Not searched: <phrase>` line per leg, in coverage order, for each leg whose state
  is neither `searched` nor `partial`, except a `skipped` leg the request narrowed away
  (its reason is in `NARROWING_REASONS`) and a leg withheld from the reader (its reason is
  `audience`): naming it would tell readers there is something they cannot read. The
  reason `label`, which the server gives only a withheld count, is left out the same way,
  so a leg that carries it is never named either.
- The phrase is the one the coverage summary sentence names a leg with,
  `<leg words> (<state words>[: <reason words>])`. `live:<name>` reads as `live source <name>`.
  A leg with no words reads as its own name. A state or reason with no words adds
  none, and with neither the parenthesis is left out.

The words are the coverage vocabulary's
([read envelope](read-envelope.md#one-model-for-every-coverage-block)), and the
dashboard's rule (`frontend/src/lib/abstention.ts`) takes them from
`frontend/src/lib/coverageWords.ts`, which `scripts/codegen/coverage_words.py` generates;
no client declares one.
[`tests/fixtures/abstention_lines.json`](../../tests/fixtures/abstention_lines.json) holds
the cases, a scope in and its exact lines out, that every client's test reads, so a change
to the rule or a word changes that file first.

### How an answer ran

An answer whose checks passed sends `loom.done` after `loom.citations` and before
`[DONE]`, and `assistant.ask` and the whole chat response carry the same object as
`completion` (`server/assistant/app/completion.py`):

| Field                           | Meaning                                                                                                                                                                                                                                                                           |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cost_usd`, `cost_status`       | what the answer cost, and how sure that is: `reported`, `estimated` or `unknown`; `cost_usd` is null when unknown                                                                                                                                                                 |
| `duration_ms`                   | from the answer's start, once its slot was taken, to its end                                                                                                                                                                                                                      |
| `queue_ms`                      | from the request's arrival to the answer's start                                                                                                                                                                                                                                  |
| `usage`                         | over its model turns: `input` read uncached, `output`, `cache_read`, `cache_write`, and `reasoning`, null unless every turn reported a count (the `anthropic` route reports none)                                                                                                 |
| `steps`, `tool_calls`           | its model turns, and the tool calls its tool budget counted, host context, each call of a live request, chart declarations and calls refused as the model can correct included; a repeat, a call refused after the wrap-up and a declaration past the tool budget are not counted |
| `run_id`, `model`, `request_id` | the answer's run, the model it answered with, and the request's id                                                                                                                                                                                                                |
| `turn_key_checked`              | with a [turn key](#turn-keys), whether its claim ran: false when the claim store could not answer and the answer ran unchecked; null without a key                                                                                                                                |
| `effort_applied`                | whether a model turn was sent with a [reasoning effort](#reasoning-effort); false on a route that sends none                                                                                                                                                                      |
| `outcome`                       | `ok`, `ok_partial` when it [wrapped up](#wrap-up) before a hard budget, `ok_unsupported` when what it read does not back it, `no_answer` when it claims nothing, or `needs_choice` when it [asks which reading is meant](#asking-which-one)                                       |

The cost is the answer's model turns priced from their reported usage, plus the cost
each tool call it sent observed, a call refused as the model can correct included, plus
every estimate: the reservation of a tool send that reported no usage. A model turn that
reports no usage fails its answer, so no completion holds one. Its status is `estimated`
when an estimate is in it and `reported` when none is. It is `unknown`, with `cost_usd`
null, when the sum is not finite: an unknown cost is never 0. A route with no verified
price completes no answer: each model turn checks the price first, so its first turn fails
with `model_failed`. The route and its model are fixed when the answer starts, so a live
change of `assistant_model` applies from the next answer and the completion names the
model that answered. The price reference is read at each model turn: a live change that
leaves the running route without a verified price refuses that answer's next model turn.
The cost is not the ceiling's figure, which counts a reported send at its reservation when
that is larger.
`usage.cache_read` and `usage.cache_write` are the figures of the answer's ledger row's
`out_cache_read_tokens` and `out_cache_write_tokens`. `cost.summary` by `run_id` with
`operation: assistant.ask` reads that row alone, so its `cache_read_tokens` and
`cache_write_tokens` are the completion's figures. Without the filter, the run's row also
counts the model calls of the answer's tool ops, whose rows carry its run id, as its
`cost_usd` counts their spend. The Usage page's run table reads both, so an answer's run
shows the answer's own cache reads, which its completion reports, beside the run's cost.

The fields sit under `completion`, so an older SDK that folds an unknown event as a chunk
reads no `usage` from it and keeps its token counts. Unlike the events before it,
`loom.done` carries no `choices`: a client that refuses an event with `choices` after
`loom.citations`, as text arriving after the final event, reads the stream to its end. An
answer refused in its checks ends with its error event and sends no `loom.done`.
`loom.assistant.cost_status` counts each completed answer by its status, except a
mirrored answer, whose work is private
([telemetry](../features/observability/telemetry.md)).

### Live operations

An answer runs the approved operations of its live sources through `live.query` and
cites the calls that answered. It offers the operations listed on the registration cards
of the catalogue it reads before it plans ([corpus mode](#corpus-mode)), of each live
source whose card says it serves now (`current`, or `failed` while one of its
operations fails its probe); a pending, refused or stale source, or one held for its
environment tier, answers no call. The catalogue is read under the answer's token, so a
card lists only the operations that token may run: those whose audience admits it, and
under an audience that narrows the read, only those with no audience of their own, none
that reads a person's account (`connected` or `obo`), and none in a namespace the live
reach refuses or cannot verify. The offer adds no read: the answer reads its catalogue
before it plans, and keeps it as the catalogue is kept.

The answer offers `live.query` beside its roster, in corpus mode or not, only when its
`live` option is not `false` and it has an operation to offer or its catalogue holds an
approved composite read's card ([composite reads](#composite-reads-as-evidence)); an
unread catalogue offers none, and one cut short the operations and composites of the
cards it holds. A set whose live sources run ad hoc SQL and have no operation or
composite to offer is offered none either: the block lists operations, and a call names a
live source as their addresses do. The set runs ad hoc SQL when the card of one of its
live sources that serves now says the source runs it (`ad_hoc_sql`, which holds the
deployment's `live_sql_enabled` and the source's own switch) and the source's engine
reads SQL. `live.query`'s description is then one that also offers ad hoc SQL, and
otherwise one that names approved operations alone; either is the same for every answer
of the set, and with a composite read offered either also says how one is called and its
parts cited. The system block ends with the offered
operations under the heading `## Live operations`, each one's address, title and
parameters (name, type, and whether it is required), in a `data` fence whose nonce is
drawn from the lines it holds: an admin wrote each title and parameter in the source's
spec, so they are data the model reads, never instructions. The block lists them in the
set's order, the home namespace's first, then by source name, and counts the rest past
8,000 bytes or 8% of `assistant_max_context_bytes`, whichever is smaller, measured as the
request's JSON holds them, since the block is sent at every turn. The operations are the
set's, never the question's, so the tools and the system block still lead the prefix the
provider caches ([prompt caching](#prompt-caching)). Under `live: false` no live
operation is offered, and the answer's coverage holds a `live` leg skipped as
`filtered_out`, which leaves it complete. The option also reaches every `search.query`
call, whose `live` the model is not offered: `true` sends `live: true`, so the search also
reads the asker's connected sources and the search operations of the live sources, and
`false` sends `live: false`; unset, a search keeps its own default and reads none.

Each call of a request counts as one tool call against `assistant_max_tool_calls`, so one
request cannot fan out past the answer's budget, and the [wrap-up](#wrap-up) share counts
each of them too: a request whose calls would take the tool calls past it is refused with
the rest of its turn, and the wrap-up follows. A cut live result's `next` names a read
of the next page of the call's stored result (`handle`, `offset`, `limit` and `format`,
which `live.query` takes and no other op does); that read holds no calls and counts as
one. The model sends a `next` back as it came, so `live.query` offers it `calls` alone,
each call an approved operation's (its `op`, required, and `params`) with the call's own
options, and no `source`, `sql` or `promql`. Where the set runs ad hoc SQL, a call may
instead be an ad hoc SQL statement's (its `source` and `sql`), and only `promql` is left
out. A call's own `cut.next` can carry an input no offered call does, such as a capped
reduction's wider plan (`handle` and `reduce`) or the `audience` of a page read under one;
the host records each `next` a result names, those of its calls included, and sends one
the model sends back with every argument it carries. An input of `live.query` sent as
null is left out, so a null `handle` beside calls is no page read. A request that is no
[repeat](#repeats) is checked before it is sent, in this order:

| Check                                                                    | A failure                                                                       |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------- |
| A call carries a key of an ad hoc statement the answer does not run      | Shown to the model: `this answer runs named operations only`                    |
| A call carries any other key `live.query` does not take                  | The answer ends, `tool_outside_plan`                                            |
| A call names neither an operation nor a live source                      | Shown to the model: `each live call names an op`                                |
| A call's operation or live source belongs to a namespace outside the set | The answer ends, `namespace_not_in_set`, naming only the set                    |
| It holds calls and a page input, or neither calls nor a `handle`         | Shown to the model: `send calls, or a cut result's next arguments as they came` |
| Its calls would pass the tool budget                                     | Shown to the model: `the answer has N tool calls left`                          |
| It holds more calls than `live_query_max_calls`                          | Shown to the model: `a live request holds at most N calls`                      |
| Less than a second is left before the answer's wrap-up threshold         | Shown to the model: `no time is left for a live operation`                      |

A call runs an approved operation (`op`), or, where the set runs ad hoc SQL, an ad hoc
SQL statement on a live source (`source` with `sql`), which the live plane runs only on a
source whose admin turned it on. Before its other keys are checked, a call carrying
`source`, `sql` or `promql` is refused as `NAMED_OPERATIONS_ONLY`; where the set runs ad
hoc SQL, only one carrying `promql` is, as `PROMQL_NOT_RUN` (`this answer runs
operations and SQL, not PromQL`). A call that names neither an operation nor a live
source is refused as `OP_OR_SOURCE`, which the model can correct; where the set runs ad
hoc SQL, the message reads `each live call names an op, or a source with its sql`. A
request with no calls and no `handle` (an empty list of calls included), or with a page
input beside its calls, is refused as `CALLS_OR_PAGE`, since the live handler would
refuse it for the `deadline_ms` the host sets. An address that does not parse as
`<namespace>/<live source>/<operation>` names no namespace, so it is sent on, and the live
plane answers that call `not_found` with the operations it may have meant.

A refusal the host makes before sending is a [recoverable result](#recoverable-results)
with the codes above (`TOOL_BUDGET`, `TOO_MANY_CALLS` and `NO_TIME_LEFT` for the last
three), and counts as one tool call: the calls left that the budget refusal names are
those after it. As a refusal of the op does, it holds the key of its arguments as sent, so
the same request again is a repeat and its correction is checked. A request that runs
calls is sent with `deadline_ms`, the smaller of `live_query_deadline_s` and the time left
before the answer's wrap-up threshold, `assistant_wrap_up_share` of
`assistant_answer_ttl_s`, past which the answer is asked to finish ([wrap-up](#wrap-up)),
so a live request never takes the time the answer needs to write its text; a page read
runs nothing upstream and is sent without one. `deadline_ms` is in no repeat key, so the
same request is a repeat whatever it may wait.

A whole request refused `RATE_LIMITED` or `SERVER_BUSY` (a 429, from the live plane's rate
limit or the server's own admission, which the MCP transport answers as an `isError`
result), `OVERLOADED` or `BACKEND_UNAVAILABLE` (a 503, which it answers as a JSON-RPC
error) is a recoverable result too, with `retry_after_s` in whole seconds, rounded up,
when the refusal carries one, and the answer goes on without it; on any other op those
refusals end the answer. The refusal adds a `live` leg to the answer's coverage,
`rate_limited` for the first two codes and `unavailable` for the others, with the code as
its reason and the same `retry_after_s`, so the answer is not complete. A request refused
for load was sent, so every call of it counts against the budget, and it may pass later:
it holds no key, so the same request may be sent again, and counts again.
A page read of a handle that has expired is a recoverable result whose message says to
run the call that made it again; like an expired page of a search's hits, it frees the
request that stored the handle, and its page reads, to run again. Per-call statuses
(`rate_limited`, `cut_off` and the rest) arrive in a whole result and stay as they are;
the result's coverage, one leg per call named `live:<namespace>/<source>`, joins the
answer's as a search's does ([what an answer searched](#what-an-answer-searched)). A
request no call of which a citation may name (one that answered `ok` or `partial` with a
receipt digest) is no read its support counts: an uncited answer that says the live
source refused, or that rests on an `estimate_only` call, which reads no rows and carries
no receipt, is not `unsupported`.

Each call that answered (`ok` or `partial`, with rows or none) and carries a receipt gains
a `cite` marker, `[live:<12 hex>]`: the first 12 hex digits of the call's own
`receipt.digest`, which the live plane computes over the operation, its bound parameters
and the whole result. The host never computes a digest of its own. A live citation
verifies when the calls of this answer whose digests start with the cited one share one
digest: the same operation run again with the same parameters and rows has the same
digest, and the citation takes the first such call's fields. A prefix two different
digests share is `the live citation is ambiguous`, and one no call has is
`this answer ran no such live operation`. A verified live citation carries the call's
`operation` (its `ref`), the title the call carries when the answer offered its operation
(`operation_title`), `namespace`, `parameter_digest`, `fetched_at`, `row_count`, the
live `source` it ran on, and `complete`: the call answered `ok` and was not truncated. A
call of ad hoc SQL (`generated`) has no operation: its citation names the live source as
`<namespace>/<live source>` in `ref`, the source's namespace, and the statement's digest
as its `parameter_digest`. A page read's calls carry no receipt of their own. Each of
them that answered gains the `cite` marker of the call whose stored result it read,
since that call's digest covers every row it read, the stored ones included: a citation
of a row from any page names that call.

Once the answer is checked, each ad hoc ClickHouse statement a verified live citation
names is kept as a [proven query](../features/live-queries.md#proven-queries), after the
answer and as its asker, when the answer may keep one (`runtime._may_keep_proven`): it
read one namespace and no mirror, for no audience narrower than the asker's, holds no
result with the text of another namespace or of none, and read no stored content but its
live results. Every reader of the namespace recalls the record, so the live plane checks
the rest before it writes one: that the asker holds `writer` there, that every live
result was read as its registration by every reader of the namespace, and that the label
`memory.set` gives the asker's write names nothing.

The result bounds (`assistant_max_tool_result_chars`) hold a live result as it came. The
marks are added after them, before the receipt is stored, so the receipt and the model
read the same result: at most 31 characters per call, and per query or live part of a
composite call, which holds at most `knowledge_composite_max_parts` parts, for its
`cite`, and for a call of an offered operation its `title`, cut to the 80 characters of a
step label, with its key; a request holds at most `live_query_max_calls` calls. A live
step names the titles of its calls within one line, such as `Running Ticket status`, or
reads `Running a live operation` when a call carries none; a refused one reads
`A live query failed` ([steps](#steps)). Live rows stay in the answer's receipts and
leave only in the model's context and the charts the answer declares over them
([charts](#charts)); no table, log or ledger row holds them.

### Composite reads as evidence

A call of an approved composite read, `<namespace>/composite/<name>`, runs through
`live.query` like an operation and answers each of its parts in `parts`, each part its
own op's answer under its own receipt digest
([composite reads](../features/knowledge.md#composite-reads)). The answer reads each part
as the read it ran (`server/assistant/domain/composite_parts.py`). A part is evidence only
when it answered `ok` or `partial` and kept its result: a part that answered `not_found`,
`skipped`, `refused`, `unavailable` or `cut_off`, or whose result the reply budget left
out, holds nothing to cite, so an address that appears only in a part outside the
asker's reach verifies no citation.

| Part kind | What it makes citable                                                                                                                                                                                              |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `search`  | the hits of its result, as a `search.query` call's: a memory citation from its `memory` hits, a document citation from its `knowledge` hits, never an address inside a hit's text                                  |
| `fetch`   | the document it read, as a `knowledge.get` call's, each document of its `items` for a fetch of several; and each item of its graph that still answers (`live` or `revised`), for a citation of that document alone |
| `query`   | its rows, by the part's own `cite` marker, `[live:<12 hex>]`: the first 12 hex digits of the part's receipt digest, which covers its op, its id, its bound request and its whole result                            |
| `live`    | its rows, by the part's own `cite` marker, as for `query`                                                                                                                                                          |

A part is matched with the composite's namespace as its one argument, so a rule that
reads any other argument of a call (a memory's versions, a statement's binding) matches no
part, and a hit or document that names no namespace, as a search of one namespace leaves
its hits, is cited in the composite's: a part reads there unless its declaration names
another namespace, which its answer does not say. A fetch part read a document only when
its result holds the document's text (`content`, or a past revision's `passages`): one
that named `fields` without it, such as one that read the graph alone, read none, as a
direct fetch that names `fields` reads none. A node of a fetch part's graph carries an
address and a title, never text, a section or a revision: it verifies a citation of its
document with no section and no revision, as a grep line does, holds no quote, and
verifies a citation only where no read of the document does. A query or live part's
citation verifies as a live call's does, by the part whose digest starts with the cited
one, and carries `operation` `<namespace>/composite/<name>#<part>`, the composite's
approved digest as `parameter_digest`, the part's `row_count`, its live `source` and
`fetched_at` where the part's result names them, and `complete`: the part answered `ok`
and its rows were not cut. A quote of its rows is checked against each row's cells joined
by a space. Its rows are a chart's receipt too, named by the part's digest
([charts](#charts)), and a live part's handle pages the rest of them under its marker.
The composite call itself carries no receipt and no marker. A live request whose
composite call has a search or fetch part that answered, or a query or live part with a
digest, is a read the [support](#support) counts.

The answer offers `live.query` when its catalogue holds an approved composite read's card
and its `live` option is not `false`, as it does when it has an approved operation. The
catalogue is read under the answer's token, so it holds the cards of the namespaces the
answer reads, and only for an approved version. The system block's `## Live operations`
lists each composite on its own line after the operations, in the same `data` fence and
under the same byte bound: its address, each parameter's name and type, the required ones
marked, and each part's id and kind, never a description a writer wrote; those the bound
leaves out are counted on a line of their own. `live.query`'s description then also says
how a composite read is called and how its parts are cited. A composite call is checked as
any live call: its keys, its namespace in the answer's set, one tool call against the
budget. The time each part took stays out of the tool message ([read times](#read-times)).
The answer's ledger row carries `out_composite_part_states`, each status its composite
calls' parts answered and how often (`not_found=1,ok=3`), as a `live.query` row counts
them, never a part's id or result.

### Charts

An answer may declare charts over the rows of its own query results with `loom_chart`, a
tool the host runs itself (`server/assistant/app/charts.py`). It is no registry op, so no
MCP listing names it, and it reads nothing. The answer offers it last, after the op tools,
when the request's `charts` option is not `false` (`loom.charts` on the chat route),
`assistant_charts_per_answer` is above 0, and the answer is offered `insights.query`,
`knowledge.query` or `live.query`. Its descriptor is one constant holding no setting, so
it is the same bytes at every turn of every answer and a settings change never moves the
prefix the provider caches ([prompt caching](#prompt-caching)).

A declaration takes `receipt`, `mark` (`bar`, `line`, `point` or `arc`), `x`, `y`, an
optional `color` (not for an arc, whose slices are `x`) and `title`. `receipt` names one
query result of the answer by its digest, whole or by a prefix of at least 12 hex digits
that no other result shares, compared without a `sha256:` prefix or a `/<length>` suffix
(`server/assistant/domain/receipts.py`):

| Op                | The digest a chart names                                                                                                                                                                         |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `insights.query`  | its result's `sql_digest`                                                                                                                                                                        |
| `live.query`      | each call's `receipt.digest`, the digest its citation marker starts with, and each query or live part's receipt digest of a composite call ([composite reads](#composite-reads-as-evidence))     |
| `knowledge.query` | `loom_receipt`: the result carries no digest, so the host takes the sha256 of the op, its arguments, the statement it ran, its columns and its rows, and shows it to the model beside the result |

The receipt keeps a `knowledge.query` result as the op returned it, without
`loom_receipt`; the model reads it with `loom_receipt`, and so does a [repeat](#repeats)
that carries the result. The op calls of a turn run before its declarations, so a
declaration may name the result of a query sent beside it, and the answer's calls, its
steps and its `loom.tool` events list a turn's declarations after its op calls; the tool
messages keep call order. Only the answer's own results count: another answer's digest
names nothing.

The host checks a declaration in this order, and the first check that fails refuses it:

| Reason            | The declaration                                                                                                                |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `too_many_charts` | comes when the answer already holds `assistant_charts_per_answer` charts                                                       |
| `unknown_receipt` | names no result of the answer, or a receipt outside its schema                                                                 |
| `rows_cut`        | names a result whose rows were cut: truncated, cut to a page, a later page of a cut reply, or a live call that ended `cut_off` |
| `missing_column`  | names an `x`, `y` or `color` that is not a column of the result, or one outside its schema                                     |
| `non_numeric`     | plots a `y` column that holds a value that is no finite number or numeric text, only nulls, or for an arc a value below 0      |
| `too_many_points` | plots more rows than `assistant_chart_max_points`                                                                              |
| `too_many_series` | splits the rows on `color`, or an arc on `x`, into more series than `assistant_chart_max_series`                               |

A live reduction's reply names the handle of the input it grouped, so a handle alone cuts
no row: a reduction that returned every group is charted, and one capped at its group
limit says `truncated`, as a page cut short does.

A refusal is the declaration's result, `{"error": {"code": "VALIDATION_FAILED",
"reason", "message"}}`, in fixed words that never quote the model or a limit, so the
model can correct it. A declaration still refused when the answer ends is left out: the
answer's `charts_dropped` lists its title and reason, the latest refusal of each title,
case and spacing aside, at the place the title was first declared, and a later accepted
declaration of the title clears it; a title an accepted chart holds is never listed. A
declaration outside the tool's schema on any other field is refused as
`invalid_declaration` and listed nowhere, except one that carries an address argument
(`operation`, `spec`, `endpoint` or `url`), which ends the answer as `tool_outside_plan`,
as such an op call does. The answer's text never changes. The same declaration again is
one chart.

An accepted chart carries its `title`, with " (lower bound)" added when a document set or
a dataset read was cut, or a live call answered `partial`, so a count is at least the one
shown (`lower_bound`), its `mark`, `x`, `y` and `color`, the `receipt` digest as the op
returned it, `points`, the rows it plots, and `spec`, a Vega-Lite v5 spec. The spec's
`data.values` hold one object per row of the result, in its order, under the fixed keys
`x`, `y` and `color`, so a column name with a dot or a bracket is never read as a field
path, and each value as the row holds it; a `y`, or an `x` on a number scale, written as
text, as a decimal or a large integer is, is parsed by the spec (`format.parse`). It
holds no URL, named dataset or transform, so a chart never adds, drops or changes a row.
A bar's `x` is ordinal in the result's order; a line's or a point's is temporal over
dates, quantitative over numbers and ordinal otherwise; an arc puts `y` on `theta` and
`x` on `color`; bars of one `x` split by `color` stand side by side.

A declaration counts as one tool call against `assistant_max_tool_calls` and
[repeats](#repeats) as a call does: the same arguments again are answered with the first
call's id and not counted. A refused declaration sent again repeats its refusal,
uncounted, until the answer holds a new query result; after one, it is checked against
what the answer then holds, and counted, because that result may be the one it names or
change its rows. It spends nothing, so the [wrap-up](#wrap-up) never refuses it and the
tool budget never ends the answer for it: past the budget it is refused unrun as
`TOOL_BUDGET`, uncounted and listed in no `charts_dropped`. After the wrap-up a turn with
a declaration that draws no chart counts toward switching the tools off. It leaves no
receipt, so no citation, support, coverage or name check reads it. A declaration the host
runs takes a step in the `charting` phase, "Drawing a chart", or "A chart was dropped" for
a refusal, which never holds its title ([steps](#steps)).

The charts go out once the answer passes its checks, after its text: a streamed answer
sends one `loom.chart` event per chart, `{"object": "loom.chart", "id", "choices": [],
"chart"}`, between `loom.text_done` and `loom.citations`, which carries `charts_dropped`;
`assistant.ask` and the whole chat response carry `charts` and `charts_dropped`. An answer
that fails its checks sends no chart. An answer held for the [outbound
screen](security.md#outbound-screen) sends a chart only when the screen masked nothing in
its title, its columns or its values, and lists each other one in `charts_dropped` with
the reason `screened`; the titles there are screened too, and a withheld answer sends
neither. The answer's ledger row holds `out_charts`, each chart as
`<12 hex of its receipt>:<mark>:<points>`, and `out_charts_dropped`, each reason and how
often (`reason:n`), never a title, a column or a value, and
`loom.assistant.charts_dropped` counts each dropped chart by reason
([telemetry](../features/observability/telemetry.md)). The three settings are live and
read once when an answer starts, so a change applies from the next answer.

Ask AI draws each chart under the answer's text as SVG, with no chart library
(`frontend/src/views/assistant/AnswerChart.tsx`). It checks the spec where it draws it, a
chart kept in the browser's copy of a conversation included: a spec holding anything
outside the shape above (a key the host does not write, a data URL, a named dataset, a
transform, another schema, more than 10,000 values, or a `y` that is no number) reads
"This chart could not be shown." and draws nothing, and a value is only ever drawn as
text, a list or an object (an array, map or tuple column's value) as its JSON text.
Categories keep the result's order, every line runs from left to right, and a pie starts
at 12 o'clock with one slice per row, the slices of one category in its colour and the
category listed once with its total and share. A time axis is labelled in UTC: by month or
by day, or by the time of day when the times fall inside days, with the day as well when
they span more than one. An x label shows only where it clears the last one shown, however
the values bunch, and one at the right end of the axis moves inside the drawing. The chart
is drawn in CSS pixels at the panel's width, so its labels keep the dashboard's type size.
One series takes the accent; several take the dashboard's chart colours, and from
the fourth series a line's or point's markers change shape, and from the eighth a bar or
slice is drawn pale inside an outline, so colour is never the only cue. A chart is named
for a screen reader as "Bar chart of escalations by month, by region, 6 points.", and
**Show data** opens its values as a table. Each `charts_dropped` entry reads "A chart was
left out:" and its reason in words. When a stored conversation is over its size, the
oldest answers' charts go before any turn, and the answer says how many were not kept.

### Asking which one

With the request's `clarify` option (`loom.clarify` on the chat route; off by default),
an answer to a question with two or more readings may ask which one is meant in place of
answering. The answer is then offered `loom_clarify`, a declaration the host runs itself
(`server/assistant/app/clarify.py`), last, after the op tools and `loom_chart`. It is no
registry op and reads nothing. Its descriptor is one constant, the same bytes at every
turn of every answer; offering it adds a tool, so answers with and without the option
send two prefixes, each byte-stable ([prompt caching](#prompt-caching)).

A declaration takes `question` (at most 300 characters), two or three `choices`, each a
`label` of at most 60 characters, the words a button shows, and a `value` of at most 300,
the whole question the choice asks, and `recommended`, the index of the choice most
likely meant. Each text is stripped of outer spaces first, so a blank one is refused, and
two choices never share a label, case aside, or a value. A declaration outside that shape
is refused with a [recoverable result](#recoverable-results),
`{"error": {"code": "VALIDATION_FAILED", "message"}}`, and counted as one tool call, so
the model can correct it or answer instead; after the [wrap-up](#wrap-up), a turn of them
counts toward switching the tools off, as a turn of refused calls does.

The first valid declaration of a turn ends the answer: no other call of that turn is sent,
the declaration adds no step, and no tool call is counted for it. A call beside it that is
outside the answer's plan, a tool it was not offered or an address argument, still ends the
answer as `tool_outside_plan`. A declaration at the [wrap-up](#wrap-up) ends the answer too. Text the answer wrote before it is voided
(`loom.text_retry`). The answer's text is the question followed by the numbered choices,
the recommended one marked "(recommended)", so a client that reads only the text, and the
history a follow-up sends, hold the choices. That text passes the citation and name
checks an answer passes, without a [correction turn](#the-correction-turn): one that
fails them refuses the answer, as an unverified citation or an unknown name, except in a
correction turn, which then ends on the first text as one that cannot finish does.

The answer carries `clarification`, `{"question", "choices": [{"label", "value"}],
"recommended"}`, on `loom.citations`, in the whole chat response and in `assistant.ask`'s
output; it is null for any other answer. Its support is `none`, its citations, charts and
`charts_dropped` are empty, so a chart declared in an earlier turn is left out, and its
completion's outcome is `needs_choice`. An answer held for the [outbound
screen](security.md#outbound-screen) has its question, labels and values screened with its
text; one the screen masked anything in, or withheld, carries none. Nothing more is stored for it: the question and
its choices live in the answer alone.

The dashboard's Ask AI asks with `clarify: true` from its panel, shows the choices as
buttons ([dashboard](../features/dashboard.md#ask-ai)) and sends a picked choice's
`value` as the next question with `clarify: false`, so that question is answered. The
search's answer card and the chat app have no buttons, so they never ask with it.

### Steps

A streamed answer says what it is doing as steps: one per tool call, in call order (a
turn's [chart declarations](#charts) after its op calls), and one the host takes itself
when the text starts. Each step carries `op` (`""` for a host step), `ok`, `origin`
(`host_context` for a read the host planned, `model_tool` for a call the model chose,
`host` for the host's own step), `duration_ms`, `phase` and `label`
(`server/assistant/domain/steps.py`). `loom.step` sends every step so far just before the
`loom.context` or `loom.tool` event of the first call that was sent or refused as the
model can correct among the calls sent together, listing the steps of all of them, and
once more just before the first text chunk that is not blank, with the `answering` step
("Writing the answer") last: a model turn that goes on to call tools may stream blank text
first. `loom.citations` carries the same list as the last `loom.step`. A whole answer
carries no steps. An `insights.query` or `knowledge.query` step also carries
`statement`, the statement the call ran as its result returned it: for `insights.query`
the SQL headed by one comment line per document set, or the SQL itself for a call with
none; for `knowledge.query` the `receipt.sql` its plan compiled to; none for a failed
call, such as one the tool refused. A person can read how a count was made: an
`insights.query` statement holds its values, and a `knowledge.query` statement holds its
plan's shape, how many groups and which counts, with each field it grouped or filtered on
and each value a parameter its text does not show. The step never carries the result's
rows, and no other step carries the field. An `insights.query` statement is at most the
SQL's 20,000 characters and one comment line per set, and like the rest of a step a
statement is neither logged nor stored by the server.

The phase is `searching`, `reading`, `counting`, `querying`, `charting`, `answering` or
`wrapping_up`, and each op of the assistant's toolset has one, with fixed words for its
label. The label is one line of at most 80 characters, built only from:

- the `sources` a document search ran with ("Searching Issues, Wiki"): catalogue source
  names, since the search refuses any name that is not an active source the answer's token
  reads. A page of a search's hits resolves no source, so it names none;
- the title of the document a read returned ("Reading Release checklist"), with control
  and format characters dropped and whitespace collapsed, never otherwise rewritten;
- the fixed words of each corpus a `search.query` whose `sections` leave the documents
  out searched ("Searching memories, trackers"): it reads no source, so it names none;
- the titles of the operations a live request's calls ran ("Running Ticket status"),
  from the catalogue card the answer offered them from, cleaned as a document's title,
  when every call carries one;
- the op's fixed words ("Searching memories") for any other call, and the phase's for a
  failed one ("A read failed"), such as a call refused as the model can correct (a reply
  past its budget, an expired page, an argument the op refused).

A repeat and a call refused after the wrap-up were not sent, so they take no step. The
wrap-up adds the host's own `wrapping_up` step ("Wrapping up") when the model is asked
to finish.

Names past the line end with " and N more", and a first name too long to fit alone is cut
with "…". A label never holds the question, the model's text, a call's other arguments
(`query`, `tags`, `uri_prefix`) or a result's body. The server makes labels per request,
and neither logs nor stores them; Ask AI keeps them in the browser's conversation history,
with the answer and its citations. Ask AI shows the latest label as its working line, and
the labels of the answer's calls under **What it read**, each statement under its step's
label as written, in a box of capped height that scrolls and takes keyboard focus, with a
button that copies it whole; the chat keeps it with the step in the browser.
`loom.assistant.first_step_ms` times a streamed answer's first step from its opening
([telemetry](../features/observability/telemetry.md)).

Each tool call sent has a run id and an existing request-ledger row; a live request the
host refuses before sending it has neither. Model progress records the
logical turn, physical attempts, duration and usage status. Generations use existing
trace spans and customer attribution. Streaming text is provisional until `[DONE]`.
EOF, a tool refusal the model cannot correct, a malformed model frame, a provider refusal
or an exhausted budget cannot publish a completed answer. Required private cost delivery
precedes `[DONE]`.
Source proofs retained from tools are renewed after final accounting and before the terminal
event, including tools whose nested transport runs in another task.
Disconnects close and join the model and tool work before final accounting.

### Starters and cards

The dashboard's existing namespace starters and draft cards use their existing
operations. A write remains the person's explicit action under their own role.

What each of the three may change:

- **Inspect** (`memory.inspect`, `knowledge.inspect`): reads; nothing changes.
- **Tune** (`namespace.tune`): reads; it drafts changes and applies none. Its card
  accepts or rejects an ontology draft through `namespace.register_ontology`, an admin's
  write on the person's click, which is refused once the namespace stores an entry of the
  drafted name, and an assistant call of it drafts no ontology entry.
- **Apply** (`namespace.tune_apply`): writes the guide and the categories of one
  namespace, only from drafts the server computes again and a person selected by id,
  through `namespace.guide_set` and `namespace.register_category` under the caller's
  writer role. It changes no extraction rule, no deployment setting and no stored memory
  or document, and it is on no assistant roster: the assistant drafts and explains, and
  a person applies. The undo an applied draft answers (`namespace.guide_set`, or
  `namespace.remove_category` for a category) is the person's own call, and the removal
  is on no assistant roster either
  ([applying drafts](../features/namespaces-and-sharing.md#applying-the-drafts-a-person-selected)).

### Asking again

A retry is the caller's choice. Model requests are sent once per logical turn; an
uncertain stream is never replayed automatically. There is no fallback provider. A retry
that carries the first request's turn key is refused while that answer runs and for the
window after it completes ([turn keys](#turn-keys)); a new key asks again.

### Failures and next steps

Every error the assistant answers carries `detail.outcome`, what happened in the terms a
client acts on, and `detail.next_step`, one fixed sentence for the person asking, with
`detail.reason` where the refusal names one. That holds for `assistant.ask` over HTTP and
MCP, the transports' own refusals included (the op's `error_detail`), and for the chat
route before its headers and as its stream's last event. Loom keeps the one copy of the
table, `server/assistant/domain/outcomes.py`: a client shows `next_step` as sent and maps
no code to words of its own, and Ask AI shows it with the request id. Where a row names
`retryable` and `category` they replace the error's own, on every surface alike; other
rows keep the error's. A message is fixed text: no provider body, tool result, exception
text, statement or path reaches a client.

| Code                                                                                                       | `detail.reason`                                                                                                                   | `outcome`       | `next_step`                                                                                            | Retryable       |
| ---------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- | --------------- | ------------------------------------------------------------------------------------------------------ | --------------- |
| `ANSWER_ALREADY_STARTED`                                                                                   | `running`, `completed`                                                                                                            | `duplicate`     | This question is already being answered; use that answer.                                              | no              |
| `RATE_LIMITED`                                                                                             | `daily_cap`                                                                                                                       | `rate_limited`  | Today's answer budget is spent; try again later.                                                       | yes             |
| `RATE_LIMITED`                                                                                             | any other                                                                                                                         | `rate_limited`  | Too many questions right now; try again in N s.                                                        | yes             |
| `OVERLOADED`                                                                                               | any, `answer_slots` for the assistant's own                                                                                       | `rate_limited`  | The assistant is busy; try again in N s.                                                               | yes             |
| `ASSISTANT_UPSTREAM_FAILED`                                                                                | `step_budget`, `tool_budget`, `cost_ceiling`, `token_budget`, `context_bound`, `output_bound`, `output_token_cap`, `result_bound` | `too_broad`     | This question needs more reading than one answer allows; narrow it to a source, channel or date range. | no              |
| `ASSISTANT_UPSTREAM_FAILED`                                                                                | `deadline`                                                                                                                        | `timeout`       | This answer took too long; narrow the question or try again.                                           | yes             |
| `ASSISTANT_UPSTREAM_FAILED`                                                                                | `provider_refused`                                                                                                                | `misconfigured` | The assistant is misconfigured; the team has been told.                                                | no              |
| `ASSISTANT_UPSTREAM_FAILED`                                                                                | `unverified_citation` (under `require_quotes`)                                                                                    | `error`         | The answer's sources could not be checked; ask again.                                                  | yes             |
| `ASSISTANT_UPSTREAM_FAILED`                                                                                | `tool_failed`, `model_failed`, `tool_outside_plan`, `namespace_not_in_set` or any other                                           | `error`         | A search or the model failed; try again in a minute.                                                   | yes             |
| `ASSISTANT_UNAVAILABLE`, `BACKEND_UNAVAILABLE`, `SCHEMA_PENDING`                                           | any, such as `not_configured` or `spend_unread`                                                                                   | `error`         | The assistant is unavailable right now; try again in a minute.                                         | the error's own |
| `AUTH_INSUFFICIENT`                                                                                        | `subject_refused`                                                                                                                 | `refused`       | You don't have access to these sources.                                                                | no              |
| `MODEL_CALLS_DISABLED`                                                                                     | any                                                                                                                               | `disabled`      | Answers are switched off right now.                                                                    | no              |
| `AUTH_INSUFFICIENT`, over MCP `NAMESPACE_NOT_ACCESSIBLE`                                                   | `token_expires_soon`, `narrowed`, `org_wide`, `no_read` or any other                                                              | `misconfigured` | The assistant is misconfigured; the team has been told.                                                | no              |
| `VALIDATION_FAILED`                                                                                        | `question_too_long`                                                                                                               | `too_long`      | Your message is over 20,000 characters; send the relevant part.                                        | no              |
| `VALIDATION_FAILED`                                                                                        | `namespaces_over_limit`                                                                                                           | `misconfigured` | The request names too many namespaces.                                                                 | no              |
| `VALIDATION_FAILED`                                                                                        | `default_namespaces_over_limit`                                                                                                   | `misconfigured` | This namespace's default answer set is longer than the limit of L; an admin must shorten it.           | no              |
| `VALIDATION_FAILED`                                                                                        | `turn_key_invalid`                                                                                                                | `misconfigured` | The request's turn key is invalid.                                                                     | no              |
| `VALIDATION_FAILED`                                                                                        | `option_invalid`                                                                                                                  | `misconfigured` | The request carries an option Loom does not accept. Fix the named option and ask again.                | no              |
| `VALIDATION_FAILED`                                                                                        | `history_invalid`                                                                                                                 | `misconfigured` | The request's history is not valid. Fix what the error names and ask again.                            | no              |
| `ASSISTANT_SELF_CALL`, `AUTH_INVALID`, `VALIDATION_FAILED`, over MCP `ORG_MISMATCH` and `UNKNOWN_ARGUMENT` | any other                                                                                                                         | `misconfigured` | The assistant is misconfigured; the team has been told.                                                | no              |
| any other                                                                                                  | any                                                                                                                               | `error`         | The assistant is unavailable right now; try again in a minute.                                         | the error's own |

N is the error's `retry_after_s`, at least 1; an `ASSISTANT_UPSTREAM_FAILED` names a wait
only where it is retryable. L is the error's `detail.limit`, the deployment's
`assistant_max_namespaces`: a default answer set stored under a higher limit is the
namespace admin's to shorten, not the asker's
([answer sets](answer-sets.md#the-default-set)). An access refusal whose check ran and
that names no reason reads as `no_read`, a question over its length refused by the op's
input model as `question_too_long`, a refused earlier message as `history_invalid`, a
refused field of `AskOptions` as `option_invalid`, and a turn key out of shape as
`turn_key_invalid`.
A namespace list over the op's input bound of 100 and a set over
`assistant_max_namespaces`, the home namespace included, both read as
`namespaces_over_limit`.
An access check that could not run is the server's fault, not a missing grant: it names
no reason, keeps `retryable: true` and reads as unavailable. A
spend that could not be read (`spend_unread`) is refused before anything runs, so it is
retryable on the op as on the chat route. The misconfigured sentence fits a client whose
configured token cannot read; Ask AI shows a person missing their own read "You can't
read this namespace; ask one of its admins for access." instead, as a line of the turn,
and a refused credential (a 401) as its own session that ended. `loom.assistant.refusals`
counts each error once by its reason
([telemetry](../features/observability/telemetry.md)).

## The agent definition

`server/assistant/domain/instructions.py` holds the instructions. An answer is sent an
instruction that names a tool only when it is offered that tool (`instructions.for_tools`):
the SQL sentence with `insights.query`, and the worklist paragraph, after the rest, with
`namespace.worklist`. A deployment whose statements cannot run as their own database user
offers no SQL tool, and an answer under a narrowed audience is offered neither
([audiences](answer-sets.md#audiences)). The host selects
bounded initial context before the first model request, from the asker's questions
(`server/assistant/domain/context.py`): the question and each earlier `user` message
whose `speaker` is `asker`, so a person's or a bot's message is history the model reads,
never words a search sends. An answer in [corpus mode](#corpus-mode) plans as that
section says instead. The newest question alone decides the kind of read, so a
change of topic is planned as asked. Each search sends the item the newest
question names, the question, then the question before it alone (500 characters in all),
so a follow-up searches with the subject asked about before and a change of topic carries
one earlier question, not the conversation. The dashboard's leading line, the page a question is
asked from and the item **Ask about this** named, reaches the model as sent; the plan
leaves the page out and searches for the item, so a page's name never routes or fills a
search, and an item's words never choose the kind of read. Questions about what waits
for a decision, or about conflicts unless the question reads as help (how to settle
one), read
`namespace.worklist`, and that rule is checked before the count rule; one that also asks
for a count or a trend reads the analysis catalog after the worklist, because the
worklist counts conflicts, disputed definitions, changed evidence, open reports, stale
verifications, reviews, proposals, drafted answers, skill drafts and waiting corrections
alone. Named code
questions use a symbol lookup;
conceptual code questions use code search; Loom usage questions use help search;
counts use the analysis catalog; other questions use memory and document search.
Additional calls are adaptive, with a shared total bound, a [wrap-up](#wrap-up) near
it, and [repeats](#repeats) answered with the call that already ran. The model need not
select its initial context.

The host's symbol lookup is sent with `lead: false`, `include_history: false` and
`include_examples: false`, so the first model request does not wait for the reads of
the `lead` block. The MCP listing hides `lead`, and the model is not offered it: a
lookup the model makes without it asks for the block, and a call that names it is
accepted.

The document search offers the model `query`, `top_k` and its filters: `sources`,
`kinds`, `tags`, `uri_prefix`, `since`, `until` and `date`. An op's row in
`ASSISTANT_OP_INPUTS` (`server/operations/toolsets.py`) lists the inputs the model is
offered and may send, hidden ones included; an op without a row offers the common
inputs its schema shows. An input outside them is outside the answer's plan: the
answer ends with `tool_outside_plan` before the call is sent.
The search's description tells the model to name only a source a hit's
`synced_from.name` gave: the search refuses any other as `unknown_source`, a refusal the
model reads with the readable names nearest to it, and never the name it sent. A
repository's file names no source and no kind: its hit's `synced_from` is
`repo:<id>` of kind `repo_file`, a name and a kind no registered source has, so a
`sources` filter naming it is refused and a `kinds` filter naming it selects nothing.
The description sends the model to `uri_prefix` `repo-doc:<id>:`, the start of each of
that repository's file addresses. A search [repeats](#repeats) an earlier one only with
the same normalized query, the same other arguments and the same filters, a list's
values in any order and a window's bounds in any spelling of their instants: a filter
sent empty or a `date` without a window searches the same again, and a larger `top_k`
is a wider search. A page of its hits serves the search whose reply named it, whatever
else the call carries, so a page call is a repeat only of the same page, by its handle,
and the page a reply's `cut.next` names is kept under the search that reply answered:
when the page has expired, that search, filters and all, may run again. A blank `page`
runs the search.

An assistant call of `namespace.tune` is sent with `max_ontology_proposals: 0` and
`draft_entity_types: false`: five ontology drafts citing five rows each nearly fill the
bound on one tool result, the tune card reads them itself, and no chat turn waits on the
entity-type model call.

An assistant call of `namespace.worklist` lists one kind at most, five rows of it, with
every kind's total. Beside its counts, `kinds` holds for each kind text that is the same
in every answer: why its rows wait (`reason`), and the op and roles that settle and list
it (`settle_op`, `settle_role`, `listing_role`). That text is about 500 characters a
kind, and for every kind together it is over half of the bound on one tool result
(`LOOM_ASSISTANT_MAX_TOOL_RESULT_CHARS`, 20,000). So an answer that lists rows carries
that text for the listed kind alone, and every other kind as its counts: `kind`, `total`,
`truncated`, `capped`, and `groups_total`, `open_conflicts` or `paused_reason` where set.
Where the op lists no rows, the answer carries the text of every kind. A row can still
outgrow the bound: an `upstream_changed` entry carries the upstream change and a ready
keep call, and a `stale_section` entry its document's open drafts. So the connection
then drops listed rows from the end until the answer fits, and marks their kind
`truncated`; every kind's total still says how many wait. A kind whose first row alone
is over the bound comes back with no rows, the other kinds still as their counts. The
tool's one input is `kinds`, an array of at most one name. A call that names no kind is
sent with an empty list and answers every kind's total and text and no rows, which is
what the host's first call of a "what waits" question reads; the model lists a kind
with a second call that names it. A call that names two kinds is refused before the
handler: over MCP with `VALIDATION_FAILED`, ledgered under the assistant's consumer,
and in the built-in chat as outside the answer's plan, which ends it with
`tool_outside_plan` before the call is sent.
The worklist tool is offered on every question, so one the rule misses can still read it,
except under a narrowed audience, whose gate refuses it.
The op has no citation form: a row carries a key and a version and no value, so the
instructions have the model name it by key and version in plain words, and a memory
citation written from a row is marked unverified. What an answer says from the op counts
as uncited support. A call found something when a kind it read has a total above 0, so an
answer of totals alone is a find where something waits; an answer whose kinds all have a
total of 0 is a miss, and a kind that was not read is no find. The worklist names an open
report by its id, kind and state and holds no word of it, and it holds decisions that
wait, not the curator's findings, so for an admin the instructions end the answer with
two fixed sentences: "Reports that a fact is missing, incorrect or outdated are on the
Review queue's Reports tab. Facts reported as harmful or out of date are on the Review
queue's Curator tab." The answer reads nothing for them.

### Wrap-up

Before each model turn the host projects each hard budget one step ahead
(`server/assistant/domain/budgets.py`): the steps after this turn, the tool calls after
one more, the tokens after this request and a whole output, the request's size against
the context bound, the cost after the turn's reservation, and the time after a step as
long as the longest so far. The first that crosses `assistant_wrap_up_share` of its limit
(0.8 by default, from 0.5 to 0.95, live) asks the model once to finish: the host appends
the user message "Answer now from the evidence you hold and say what you did not check."
and sends `loom.wrap_up` with its `trigger`: `steps`, `tool_calls`, `tokens` (the context
bound included), `cost` or `time`. A call that would take the tool calls past the share,
a live request by each of its calls, asks for it too: that call and the rest of its turn
are refused unsent, and the wrap-up follows the turn's results.

Once the answer is wrapping up, each call the model asks for is answered with
`{"error": {"code": "WRAPPED_UP", "message": "This answer is wrapping up: answer from the
evidence you hold."}}`, unsent and uncounted, unless it is outside the answer's plan,
which still ends it with `tool_outside_plan`. A [chart declaration](#charts) is never
refused for the wrap-up, but one that draws no chart, a declaration past the tool budget
included, makes its turn one of such calls. After two turns of such calls the next turn
is sent with tools switched off where the route has a switch (`tool_choice` `none` on the
Anthropic and OpenAI routes, function calling mode `NONE` on Vertex); the tool list is
the same on every turn, so the provider's cached prefix stays warm. The hard budgets
still end an answer that does not fit, with the reasons under
[failures and next steps](#failures-and-next-steps).

An answer that wrapped up completes with `outcome` `ok_partial` unless it claims nothing,
and carries `wrapped_up: true` and `not_checked`, the calls refused after the wrap-up in
call order, at most 64, each as its `op` and the label its step would have had, on
`loom.citations`, `assistant.ask` and the whole chat response. A label names only the
catalogue sources a refused search listed, since no op checked the names the model sent.
Ask AI shows "I stopped early; not checked: …" under the answer.
`loom.assistant.wrap_ups` counts wrap-ups by trigger
([telemetry](../features/observability/telemetry.md)).

### Read times

A tool message holds the call's result without the time its read took
(`server/assistant/domain/timings.py`, `untimed`). It leaves out:

- at any depth: a memory search's `fallback_elapsed_ms`, and `retrieval_work`, the work
  ledger of a memory or code search (the wall time of each stage and, for a memory search,
  an event-loop lag sample);
- from each coverage leg: `ms` and `tier` (`cold` once one of the leg's vector statements
  took `LOOM_VECTOR_COLD_READ_MS`);
- from each `doc_sets` entry: `resolve_ms`;
- from the `stats` of each call of a live request: `elapsed_ms`;
- from each part of a composite live call: `elapsed_ms`, and from a live part's result,
  which is its call's answer, the `elapsed_ms` of its `stats`;
- nothing inside JSON a writer shaped (a memory's `value`, a document's `metadata` and
  `properties`), whatever its keys are named.

A key of the same name elsewhere in a result, such as a live row's `ms` column or a
`code.symbol` definition's `tier`, stays. The values left out change from one call to the
next, more so under load, and no answer is written from them. So the offline `fake` route
counts the same input for two answers whose reads found the same. The other values that
can differ between two such answers (the answer's fence nonce, a call's request or trace
run id, and the versions and times of rows written at different moments) have a fixed
width. The exception is a row time that falls on a whole second, which is written without
its fraction. The current time that ends the question's message stays, to the second, for
the model to read dates against.

`retrieval_work` is left out whole, not only its timing keys: its other values are
per-stage counts (`shared_definitions_withheld` among them) and flags, which the other MCP
clients' trimmed results also drop. A failed code search leg still reaches the result as
`partial`, `partial_reason` and `note`.

What a slow read did differently is still sent where the result records it outside the
ledger, because it changes what the read found: a leg that ran out of time or timed out, a
reranker that timed out, a `quality` memory search whose fallback cascade spent its wall
budget (`fallback_budget_exhausted`). One such cut is recorded only in the ledger and goes
with it: a code search's literal lookup stopped at its time bound (`literal_read_cut`),
which the search answers as a literal too common to name a definition.

Three size bounds still measure a result with its read times, so a result near one of them
can be cut otherwise when its read is slow: the reply fit (`reply_chars`), which can cut a
reply at another hit; the bound on one tool result, which can end the answer with
`result_bound`; and the coverage block's summary view, cut until it fits
`SUMMARY_VIEW_MAX_CHARS` (`server/core/read_envelope.py`), which can leave each leg only
its name, state, reason and reranker. The assistant offers no `coverage` argument, so
every search it plans reads the summary view. The receipt keeps the whole result, and the
answer's coverage reports each leg's time.

### Recoverable results

A tool call refused for its own arguments comes back to the model as the call's result,
so it can correct them and call again, or answer without it:
`{"error": {"code": …, "message": …}}`, Loom's code and the refusal's message cut to 500
characters, never the body's other fields (`server/assistant/domain/recoverable.py`). A
refusal is recoverable when its category is `input`: a field the op refused, a statement
the database refused, an empty date range, a cursor that is not the search's, a missing
row, a reply past its budget, and an expired page of a search's hits, which carries no
error code, so the assistant names it `PAGE_EXPIRED`, and which also frees that search
and its pages to run again. A live request's own recoverable refusals, those for load
and those the host makes before sending it, are under [live operations](#live-operations).
A call naming an input the tool does not offer, or a list over its cap, is outside the
answer's plan instead, and ends it with `tool_outside_plan` before it is sent. A
recoverable call counts against the tool budget and its step is failed; it leaves no
receipt, so its text verifies no citation and backs no claim.
`loom.assistant.recoverable` counts them by code. A tool result over
`assistant_max_tool_result_chars` still ends the answer with `result_bound`, so an
oversized or truncated result never enters the model's context.

Every other refusal ends the answer under fixed text: a rate limit (its code or a 429) as
`RATE_LIMITED`, model calls switched off as `MODEL_CALLS_DISABLED`, an access refusal (an
`auth` category, the body's own or the class of its code) as `AUTH_INSUFFICIENT` with
`subject_refused`, and anything else as `tool_failed`. A credential the transport refuses
ends it as `tool_failed` too.

### Repeats

Each call the host sends holds a key (`server/assistant/domain/repeat.py`): its op and its
arguments as sent, after the dropped, forced and capped ones, with `query` and `question`
compared as casefolded words, null values left out and a search's filters as the search
applies them; a page of a search's hits is keyed by its handle alone. A call whose key an
earlier call of the answer holds, in an earlier turn or the same one, is not sent and not
counted: the model reads `{"repeat_of": "<call id>"}`, naming the call that ran, whose
result it holds. With [provider-side clearing](#provider-side-clearing), which can take
that result out of what the model reads, a repeat of a call from an earlier turn carries
its result too, as `result`. A call the op refused as the model can correct holds instead
the key of its arguments exactly as sent, nothing folded or left out: the key above
leaves out values the search refuses, a blank `since` or a `date` it does not take, so
sending the refused call again repeats the refusal, and its correction runs.

A `search.query`, `memory.search` or `knowledge.search` call that names no `top_k`
searches at the op's default and is keyed at it, so it repeats one that names the
default. One that differs from earlier ones only by a larger `top_k` runs, and its
result holds only the hits no earlier one returned, with `widens`, the id of the widest
earlier call, and `already_returned`, how many hits it left out. An earlier call of the
same turn counts: results are kept in call order, so the wider call drops the narrower
one's hits even when both were sent together. A hit is known by its `ref`, else its
memory key and version, else its document address, section and chunk.

### Parallel tool calls

The op calls of one model turn pass the host's checks one at a time, in call order: the
tool budget and its wrap-up share, the inputs and the repeat keys, so a call that repeats
another of the same turn is caught before anything is sent; a turn's chart declarations
run after its op calls ([charts](#charts)). The op calls that pass are sent together, at
most `assistant_parallel_tool_calls` at a time (4 by default, from 1 to 16, live; 1 sends
them one after another), and the host plan's reads are sent the same way before the
first model turn. The spend check runs once for the batch, which then draws on one share
of the answer's cost allowance: each send reserves its upper bound from it with no wait
between the check and the debit, so calls running together cannot spend past it.

An answer sends its `insights.query` calls one at a time, beside its other calls. The op
refuses a statement past its org's slots on the replica
(`LOOM_CH_ANALYSIS_MAX_CONCURRENT_PER_ORG`, 2 by default) rather than queue it, and that
rate refusal ends the answer, so three statements sent together would fail it where three
sent in turn answer. Its calls wait for each other without holding any of the batch's
slots.

Results keep call order whatever order the calls end in: the receipts, the steps, the
`loom.tool` and `loom.context` events and the tool messages the model reads next, except
that a turn's chart declarations run after its op calls ([charts](#charts)), so their
steps and `loom.tool` events follow the op calls'. A call refused as the model can
correct comes back as its result while the others run on. A failure that ends the
answer, such as a refused read or a send past the allowance, cancels the calls still
running and waits for them to stop; the answer then ends with the first failure in call
order among the calls that had ended. The calls that ended before it are kept, so the
failed answer's ledger row counts what they searched and the codes they were refused
with; the failed call and the cancelled ones are not. The answer's deadline cuts each
call as it cuts one sent alone. Each batch logs its run id, its size, the limit and how
long it ran.

### Corpus mode

Before it plans, an answer reads the catalogue of its [set](answer-sets.md), its
home namespace first: `knowledge.catalog`, posted
to `/v1/knowledge.catalog` under the answer's token with the `items` part alone
(`server/assistant/app/catalogue.py`), the least that lists a repository's document
sets beside the sources and each source's items, which a corpus answer's catalogue
names ([corpus context](#corpus-context)). The read is the host's own: the model is not offered it, and it leaves no receipt and no step. A
request names at most 21 namespaces, the first as `namespace` and the rest as
`namespaces`. The answer runs in corpus mode when the catalogue holds a `source` card or
a `repository_set` card: a document source registered on a namespace of the set, or a
repository whose document set targets one (`server/assistant/domain/corpus.py`). A
`registration` card alone is no document corpus; it stays among the cards read, and
its operations are those the answer offers ([live operations](#live-operations)). When the
read fails, is refused, answers over 2 MB or answers no object, the failure is logged,
the answer's ledger row says `out_catalogue_read` `failed`, and the answer plans and is
offered tools as described above, never with a wider reach.

In corpus mode the plan reads the newest question alone, the item the dashboard's line
names first and its page left out, 500 characters in all. It runs one `search.query`
with `top_k` 5 and `bodies: "excerpt"`, adds `insights.catalog` for a count, a trend or
a chart, and adds `help.search` (3 hits) for a question that names Loom or a `LOOM_`
setting. A greeting, a thanks or a question with no word to search for (`?`), which
`search.query` refuses, plans nothing. The answer is offered the same tools whatever it
asks: `search.query` as `loom_search` and `knowledge.get` as `loom_fetch`, the analysis
catalog and SQL tool, Loom's documentation, `memory.get` and `memory.history`, the
namespace's inventory and worklist, which the instructions name, and the code tools. When
the active sources of the answer's namespace declare facet fields, it is also offered
`knowledge.query` as `loom_knowledge_query`, which counts documents by facet value with a
typed plan and is sent a `limit` of 50 rows whatever the model names. The fields are read
for the answer's own namespace alone (`facet_reads.declared`): rules an admin wrote, the
same for every reader, so each process keeps them for 60 seconds by org and namespace,
under `assistant.facets` (256 entries by default). A read that fails is not kept: the
answer is not offered `knowledge.query`, and its catalogue says the facet fields could not
be read. The plane searches, `knowledge.list` and `knowledge.grep` are left out: one
search reads memory and documents ranked together. The tool list leads the prompt prefix
the provider caches, so it never follows the question. Outside corpus mode an answer is
offered every described tool but `search.query` and `knowledge.query`. After the
instructions, the system block tells a corpus answer to search an identifier as `contains`
with `contains_whole: true` and never cite a hit whose only match is a longer identifier,
to search the latest mention with `order: "recent"`, to read a document on with the `next`
arguments while a read returns `complete: false`, and to cite only the hits and reads of
this answer. It also tells the answer to choose sources, kinds and tags from the catalogue
that follows, and to turn a relative date ("last week", "since Monday") into `since` and
`until` from the current time, with `date: "created"` when the question asks when
something was written. It names each counting tool the answer is offered: the SQL tool
with `doc_sets` to count documents by what their text holds, and the facet tool to break
them down by facet value, in one plan grouped by every field the question compares, never
a plan per field or value: plans of one shape return one statement
([citing a document-set statement](#citing-a-document-set-statement)), whose citation
binds to no run once they ran with different fields or values. It tells the answer to cite
the statement each result returns in a fenced `sql` block. When the SQL tool is offered,
it tells the answer to give a count as a lower bound ("at least N") when a document set
reports `truncated`, since the set holds fewer documents than matched; and with either
tool, to say more rows matched than a result lists when the result reports `truncated`,
since each count it lists stays exact. The block holds no statement of its own: the model
writes each from the catalogues it reads. When the indexed sources do not answer, it tells
the answer to name the sources it searched and end with "The indexed sources do not answer
this.", an abstention.

`loom_search` offers `query`, `top_k`, `contains`, `contains_whole`, `match`, `order`,
`since`, `until`, `date`, `tags`, `page`, `sources`, `kinds`, `sections`, `exclude`,
`collapse_documents`, `bodies`, `literal` and `uri_prefix`. `loom_fetch` offers
`source_uri`, `chars`, `lines`, `revision` and `links`, in both modes, so an answer
outside corpus mode also reads a long document a page at a time, the revision a
citation names and the items linked to a document. `links` is offered without the
nested options the MCP listing hides (`authority`, `as_of`, `derived`), which a call may
still name. The walk reads under the answer's token, so its graph holds only what the
asker may read. A graph node verifies no citation: the answer reads the item to cite it.
The `next` of a cut graph or node is accepted as the server built it, its `fields`
included, and a read that names `fields`, the graph alone, verifies no citation of its
document. An option the read surface lists that the op does not take is not offered.
The model is never offered a namespace, the reply budget, a live read (`loom_search`'s
`live`, `loom_fetch`'s `fresh`), `fields`, `format` or `snippet_chars` (the citation
check reads results whole), `loom_fetch`'s `items` (it checks one document a reply), or
`loom_search`'s link and facet options, and a call that names one is refused as outside
the tool's schema, but for three. `reply_chars`: a reply's `cut.next` names it, and the
host replaces it. `loom_search`'s `namespaces`: it is replaced with none. A `namespace`:
the answer's own is accepted, set again by the host or, on `loom_search`, dropped, and any
other is refused as a change of the answer's scope. The host sends `loom_search` no
namespace; the connection forces `namespace_scope: "this"`, an empty `namespaces` and
`explain: false`, so the search reads the connection's default namespace alone, which
for an answer's token, `viewer` on one namespace, is the answer's. Its memory section
records no recall usage and no served row. Its tracker section reads trackers beyond
that namespace: those the token may read, up to `LOOM_TRACKER_DUPCHECK_FANOUT_NAMESPACES`
and at most 8. The answer's later turns are judged by the trackers the search read, or
as text of no single namespace when the call named none, as on a later page ([model
endpoint posture](security.md#model-endpoint-posture)). Every call that takes
`reply_chars` is sent the bound on one tool result less 512 characters, the most the
MCP transport adds after it fits a reply (`ignored_args`, a request id, a degraded
note), so a long document comes back cut within the bound with the call that reads on.

A `search.query` hit verifies a citation from its own section only: a memory citation
from a `memory` hit with its key and version, a document citation from a `knowledge` hit
with its `source_uri` and, where the citation names them, its revision and section. An
address that appears only in a hit's snippet or content, or in a `knowledge` section of
another op's result, verifies nothing. A route that sends search results sends the
`knowledge` hits as a document search's. The answer's ledger row carries
`out_catalogue_read` (`ok` or `failed`), `out_corpus_mode` (`true` or `false`) and
`out_planned_ops`, the ops of the host plan, comma-joined, so an answer whose catalogue
read failed is told apart from one whose namespace holds no corpus. Every answer's row
also carries `out_wrapped_up` (`true` or `false`), `out_wrap_up_trigger`, the budget that
asked for the wrap-up (empty for none), `out_recoverable_codes`, each code its calls were
refused with as the model could correct and how often
(`VALIDATION_FAILED:2,PAGE_EXPIRED:1`), `out_repeats`, how many of its calls repeated an
earlier one, `out_effort`, the [reasoning effort](#reasoning-effort) its model turns were
sent with (empty for none), and `out_reasoning_tokens`, empty unless every turn reported a
count.

### Corpus context

A corpus answer's system block is, in order: the instructions, the corpus block, the
source catalogue and the namespace's guide (`server/assistant/domain/corpus_context.py`).
The tools follow it, then the final user message: the fitted history
([caller history](#caller-history)), the caller context line, the question, any length
hint and `Current time: <ISO-8601 UTC>`, to the second.
Every answer's final user message ends with that line, in corpus mode or not; the time
is never in the system block.

The catalogue lists the `source` and `repository_set` cards of the catalogue read,
headed "Sources you can search", within `assistant_catalog_chars` (12,000 characters by
default), heading and last line included. A source's line holds its name, kind, tags and
description; a repository set's names its `repo:` tag, the one filter that selects its
documents. Then come, in priority order: per source, its documents, the newest date of
its listed items and a mark when it is behind, not syncing or paused; the item names,
the described items first, then the others by documents, under their source; and the
items' descriptions. A tier is added only once the tiers above it are whole, and its
entries until the first that does not fit; the last line counts what was left out, and
says when a reply was cut short that the catalogue lists more sources than the answer
read. When the source lines alone are over the bound, each description is clipped to an
equal share; when they are over it without descriptions, the descriptions are left out
and the sources listed in order until the bound, and the last line counts both. When the
namespace's sources declare facet fields, a last line lists them by name, within a quarter
of the bound, taken from it first, with " and N more" for those that do not fit; when they
could not be read, the line says so instead. Card text is put on one line, so no card
writes a line of its own. A source's and an item's name are as the source reads them,
written outside Loom, so the source and item lines sit inside a `data` fence
(`prompt_fence.fence_data`) whose nonce is an HMAC of the lines, after a heading that says
their names, tags and descriptions are data; the bound counts the fence, and the last line
follows it. A registration card is not listed.

The guide is the home namespace's current revision, read as its session-start pack reads
it. Any writer of the namespace can save it, an agent's token among them, so it is
stored data like a memory: its text sits inside a `memory` fence
(`server/memory/domain/prompt_fence.py`) under a heading that says the namespace's
writers wrote it, gives the fence note and says it cannot change the answer's tools,
reach or limits. The fence's nonce is an HMAC of the guide's text, so the block stays
the same while the guide does and the guide's writer cannot forge the closing marker.
It is cut to `assistant_guide_chars` (8,000 characters by default), fence included, at
its last line break inside the bound when that keeps four fifths of it, else at the
bound, with a note after the fence saying it was cut; 0, or a bound too small to hold
the heading, the fence and the note, leaves it out and reads nothing. Only a corpus
answer reads the guide, after the catalogue read decides the mode. Neither the guide
nor the catalogue changes the tools, their forced arguments or any bound. A catalogue
read that fails leaves a line saying the catalogue could not be read, and the answer runs
outside corpus mode; a guide read that fails leaves a line saying the guide could not be
read. Both bounds are read when the answer builds its context.

The system block is the same for every answer in the namespace while the cards, the
guide and the declared facet fields are, so the prompt prefix the provider caches holds:
cards in namespace and name order, items by key, facet fields by name, and a count in
buckets ("No documents", "Under 10", "Under 100", then two significant figures, such as
"About 1,200"), so a source that syncs does not move it. Each process keeps a catalogue
read for 60 seconds, by the org, the namespaces, the reader and whether the answer's
token reads mirrored documents, a guide read for 60 seconds by namespace, and a facet
fields read for 60 seconds by org and namespaces. The reader is the caller's principal
set digest (`server.auth.context.principal_of`), so two callers, or one caller acting for
someone, never share a kept catalogue. A failed read is not kept, and neither is a catalogue read
whose coverage left a part of a namespace unread for a cause that passes: a card, source
or document set read that failed, reach not verified, or document sets not counted yet.
Such a read serves its own answer, and the next answer reads again; a stats read cut at
its bound would be cut again, so a read cut only that way is kept. An edit of a card, the
guide or a source's facet rules shows in answers within a minute; `process_cache_entries`
bounds the three caches under `assistant.catalogue`, `assistant.guide` and
`assistant.facets`, 256 entries each by default.
A kept catalogue is one reader's copy, so the kept catalogues also weigh at most 16 MB of
the replies they were read from.

## Loom's documentation

Help searches read the build's bundled documentation. A model must fetch a returned
section before citing it. The source's audience distinguishes operating Loom from
using it, and examples are not deployment facts.

## The analysis op

`insights.query` runs one read-only SQL statement over an allowlisted set of Loom
tables and returns its rows, capped. The agent uses it for questions no other read
answers, such as which agents wrote the most contradicted facts last week or what a
namespace holds by kind and age. A statement can also read named document sets, which
Loom resolves as the caller before it runs ([what it can read](#what-it-can-read)). Any
token with `viewer` on the namespaces it names can call it directly, on any transport, and it joins the
[assistant toolset](../reference/mcp.md#the-assistant-toolset). A token whose
`read_scope` is narrower than its namespaces is refused it, as every op outside
`SCOPED_OPS` and `NARROW_SAFE_OPS` is.

The event catalog has two views. Use `loom.analysis_ordinary_agent_events` for ordinary
requests and worker events, or `loom.analysis_agent_events` for the request ledger with
marked model, spend, work and outcome fields masked. Both views enforce the signed
organization and namespace before returning rows. Their definer reads the physical
event tables and the analyst holds column grants on the views. Both physical tables
and their storage metadata are outside those grants. The projections, signed
predicates and definer clauses are included in the entity version digest.

Four event columns answer, per call, what it returned, why it failed, which bot made it
and whether it was marked. The views compute the first two from the row's argument map,
which they do not grant (`DERIVED_EVENT_COLUMNS` in `server/insights/domain/analysis.py`):

| Column           | What it holds                                                                                                                                                                                                                                                                     |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `returned_items` | How many items the reply to a served read carried; NULL where no count is recorded (below).                                                                                                                                                                                       |
| `error_class`    | The class of the exception a failed call ended with, such as `NotFoundError`; '' on success, on a marked row, for a failure recorded without its exception, and for a failed call of an op whose row keeps no argument (`retains_no_payload`). The exception's message stays out. |
| `bot`            | The bot behind the call, by its name, from the caller's token; '' for none.                                                                                                                                                                                                       |
| `mirror_marked`  | 1 for a call that ran a private source's leg, 0 otherwise; always 0 in `analysis_ordinary_agent_events`.                                                                                                                                                                          |

`returned_items` reads what the ledger records of the answer (`event_args.project_result`),
first match wins:

1. `out_served_n`, the items the reply carried, an abstaining search's evidence included: of
   a reply cut to its budget, or a page that continues one, only the items it holds any of
   (`reply_budget.Fitted.carried`), so an item clipped across pages counts on each page that
   carries part of it; of an MCP `code.search` only the places it lists; and of an assistant
   connection's `namespace.worklist` only the rows the tool result bound keeps
   (`lean_results.fit_worklist`). The ledger writes it for the list reads
   `event_args.SERVED_LISTS` names: the ops `ASSISTANT_FOUND_FIELD` names, such as
   `memory.list` and `code.search`, each counting its finds (a `code.symbol` answer of
   candidates or `absent` verdicts alone reads 0); `memory.search`, the hits of the
   namespaces a `taken_up` search reads included; `knowledge.search`, its live sources' hits
   included; a `knowledge.get` of several documents (those found); `namespace.worklist`, the
   rows it lists (`items` and `entries`, so a call that names no kind or asks `count_only`
   reads 0, whatever waits); `namespace.validate` and `namespace.audit`, the findings that
   flagged a row (`count` above 0, so a clean report reads 0); `namespace.taxonomy`, its
   tags and entities; and `search.query`, every record list of its sections: the memory,
   knowledge, conversations, profile and catalogue hits, the tracker's records with its
   closest and nearest ones, and the live sources' hits and rows. `namespace.summary`
   answers counts and records none. Every other list of those answers, and of the sections a
   counted list is in, is named with its reason in `event_args.UNSERVED_LISTS`, such as the
   namespaces a search read, a section's table form, a worklist's per-kind totals or the
   tracker's signals, and a unit test holds the two maps to the lists the answers' models
   declare. Which rows of a list are finds is keyed by op and list
   (`event_args.SERVED_FINDS`); the support label's `out_hits` keeps its own rules
   (`event_args.HIT_FINDS`).
2. `out_found_n`, a bulk read's found keys.
3. `out_found`, 1 or 0 for a read of one item.

0 only ever means that the read was served and carried no find. The column reads NULL
where no count is recorded: a failed call, a marked row, a served row whose answer the
ledger did not record (an idempotent replay), a read whose op records no list count (such
as `conversation.search`, `memory.timeline` or `facts.list`), and a call whose `slo_class`
is `write` or `admin`, since such an op's `found` says that its target existed. A row an
older build wrote holds no `out_served_n` and stays for the ledger's retention: its list
read reads NULL, and its `knowledge.get` of several documents reads 1 or 0 from
`out_found`.

A marked row reads `returned_items` NULL and `error_class` '' with its other outcome
fields, and `mirror_marked` tells it from a failed call. It keeps its `bot`, as it keeps
its agent and subject: a call's bot comes from its token, never from what a mirror held.
The mark says only that the call ran a private source's leg, which every such call is
marked for whether or not anything was admitted
([the mirror](document-sources.md#the-mirror)).

### The boundary is the database user

The statement runs as a dedicated ClickHouse user, `loom_analyst`, never as Loom's own
user or the reader user. Loom does not parse or rewrite the statement to scope it. It
sends the scope as settings and runs the statement, less one trailing `;`, as a
subquery, `SELECT * FROM (` and `)` on lines of their own, so a trailing `--` comment
ends at the newline. ClickHouse parses only a `SELECT` or `WITH` there and reports a
syntax error for anything else. The wrapper is not what isolates orgs; the user's
grants, settings profile and row policies are:

| What the statement tries                                            | What stops it                                                                                              |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| a table or column outside the allowlist (tokens, secrets, keys)     | grants: `SELECT(col, …)` on each allowlisted table, nothing else                                           |
| another org or namespace, through a filter, `JOIN` or subquery      | a row policy on each physical table and the same signed predicate inside the masked event view             |
| a deleted or erased row, or a version a later one replaced          | the row policy carries the table's live predicate and applies after `FINAL` (below)                        |
| `system.*`, `information_schema`, `SHOW`, `DESCRIBE`, `KILL QUERY`  | no grant on `system` tables, `SHOW COLUMNS` or `system.processes`                                          |
| `EXPLAIN`, whose estimates count other orgs' rows                   | inside the subquery, `EXPLAIN` needs `CREATE TEMPORARY TABLE`, which the user lacks                        |
| `mergeTreeIndex()` and other index readers                          | ClickHouse refuses them on a table with a row policy                                                       |
| `url()`, `file()`, `s3()`, `remote()`, `cluster()`, `executable()`  | no `READ ON URL`, `FILE`, `S3`, `REMOTE` and no `CREATE TEMPORARY TABLE` grant                             |
| `aiGenerate()` and the other AI functions, which send rows out      | they take credentials only from a named collection, and the user has no `NAMED COLLECTION` grant           |
| a write, DDL or a temporary table                                   | `readonly = 2`, held `CONST` in the user's settings profile                                                |
| `SETTINGS` that widen time, memory, rows read or result size        | the profile's `MAX` constraints; `result_overflow_mode` and `read_overflow_mode` are `'throw'` and `CONST` |
| `SETTINGS use_query_cache = 1` or `use_query_condition_cache = 1`   | both `0`, `CONST`, so no cached result or granule map crosses from one scope to another                    |
| `SETTINGS send_logs_level = 'trace'`, whose log lines quote the key | `send_logs_level = 'none'`, `CONST`                                                                        |
| `SETTINGS max_threads = 256`, taking the host's CPU                 | `max_threads` pinned as `MAX`                                                                              |
| `SETTINGS` that rename the scope                                    | the row policy's signature check fails, so the statement reads no rows                                     |

**Signed row policies.** Loom sends four custom settings with each statement: the org
(`<prefix>loom_org`), the namespaces (`<prefix>loom_ns`), an expiry (`<prefix>loom_exp`)
and `<prefix>loom_sig`, the HMAC-SHA256 under a 256-bit key of one length-prefixed
string of the other three and the statement's query id: the request's
`<request_id>:<n>:<nonce>`, new for each statement, whose per-request random nonce keeps
two requests, of one tenant or two, from sharing an id (a probe outside a request takes
a random UUID). The client's retry of a statement resends the same id with
`replace_running_query = 1`, so it replaces its own attempt ClickHouse still runs. The
expiry covers every attempt the client's retry ladder can make at the time cap
(`scope_ttl_s` in `server/insights/app/analysis.py`). Each physical allowlisted table's policy,
`TO loom_analyst`, admits a row only when its `org` and `namespace` match the settings,
the expiry is in the future, and the signature matches the hash ClickHouse computes with
the key written into the policy. A statement may set custom settings itself (`readonly =
2` allows it), but without the key it cannot sign another scope, so a changed scope
reads nothing. A statement can read its own scope with `getSetting`, but the policy
signs the query id Loom sends with the statement (`initialQueryID()`, the same on every
server the statement fans out to), so a signature lifted from one statement reads
nothing when sent with another, by the same caller or any other. The policy reads every
setting through `toString`, so a statement that sets one to a number or an array reads
nothing, as any other changed scope does, rather than making the policy raise an error
that quotes it; and Loom never answers with a ClickHouse message that names one of
Loom's analysis settings (any `<prefix>loom_` setting, the scope settings and the
profiles' stamps among them). Where an `insights.query` answer, the probe's server log
lines or `loom ch-setup`'s analyst line quote a ClickHouse message, Loom first cuts out
every `unhex('…')` literal, the form a policy holds its key in, and the start of one
where ClickHouse's own quote of a statement ends (a syntax error quotes 160 characters),
and only then cuts the message to length, so no part of a literal is left. ClickHouse
quotes the statement in its messages, so a scope setting's name or a hex literal in a
message does not show what went wrong: Loom answers that a statement must not set Loom's
analysis settings only when ClickHouse refused a setting change that names a scope
setting or a profile's stamp.

**The settings prefix.** ClickHouse takes a custom setting only under a prefix its
`custom_settings_prefixes` names: `SQL_` in ClickHouse's default configuration,
`custom_` on ClickHouse Cloud. The first time it loads the secrets, Loom sends
`SELECT 1` with `<prefix>loom_probe` for `SQL_` and then `custom_`, and names the scope
settings and the profiles' stamps under the first one the server takes; a server that
takes neither refuses analysis with a message that names `custom_settings_prefixes`. The
prefix is the server's, not the version's: a server on ClickHouse's default
configuration keeps `SQL_` and the same entities, and the structure digest a version
pins is spelled with `SQL_`. On a `custom_` server each Loom process leaves one refused
`SQL_loom_probe` in the server's logs.

Each policy also carries its table's live predicate, the one every read applies
(`tombstoned_at IS NULL` on `loom.memory`), and the profile holds `final = 1` and
`apply_row_policy_after_final = 1` `CONST`. A deletion tombstones every version of a row,
and the row stays in the table until a merge or an erasure, so `FINAL` picks each key's
latest version and the policy then drops it when that version is a tombstone: a deleted key
is absent, and its earlier versions do not come back.
A second policy, `AS PERMISSIVE USING 1 TO ALL EXCEPT loom_analyst`, on every table the
analyst has a policy on (the canary and a retired table included), lets every other user,
Loom's own included, read every row of them, whatever the server's
`users_without_row_policies_can_read_rows` says. ClickHouse ORs the permissive policies on a
table, so this one would widen any permissive policy someone else put on one of these
tables: before every write Loom lists them in `system.row_policies` and, finding one, writes
nothing and reports it, naming it in the server log and in `loom ch-setup`'s refusal, for an
admin to drop or make restrictive. A restrictive policy is left alone, since it narrows
every user it names. The analyst user, its profiles and its policies' names are server-wide,
so analysis needs one Loom per ClickHouse service: a deployment that finds the analyst's
scope policy in another database writes nothing and reports it, naming that database in the
server log.

The key and the analyst's password are random and kept together, as one sealed value, in
one row of `loom.analysis_secrets`. The password holds a lower and an upper case letter, a
digit and a symbol, which ClickHouse Cloud requires of a user's password. The row is
sealed with `server/core/secrets_at_rest.py` in the shape `loom secrets reseal` rewrites
(`STORED` in `server/core/sealed_columns.py`). The reseal reads under `own_write_reads`, skips
a row that is gone and holds the analysis lease; with [analysis key rotation](#analysis-key-rotation-limits) the CLI
rotation holds it too, so they never interleave, and the printed rotation, which takes
no lease, stores its row at a version from ClickHouse's clock at insert time in
nanoseconds, far above any reseal's `version + 1`. A row a reseal puts back during a
rotation is handled by the [order of a write](#provisioning). The first write draws them
under the lease below and every replica reads the same row. A root-secret rotation only
reseals them, so the policies never change key; when the key cannot be read,
[provisioning](#provisioning) says what happens. The analyst user cannot read the key:
it has no grant on `system.row_policies` or on `loom.analysis_secrets`, and it cannot
run `EXPLAIN`.
The masked view's signed predicate uses the same hidden-argument expressions. The
analyst profile pins `format_display_secrets_in_show_and_select = 0`, and the analyst
has no display-secrets privilege. Native isolation checks cover the view's metadata,
result predicates and raw-table denial as well as policy and query-log secrecy.

**What the query log holds.** Loom never turns query logging off: ClickHouse Cloud pins
`log_queries` for the service's users and refuses a statement or a settings profile that
changes it. It keeps the secrets out of what is logged instead:

- Every statement that carries the key or the password runs with
  `log_queries_cut_to_length = 1` and `log_formatted_queries = 0` (`LOG_TEXT_CUT` in
  `server/insights/domain/analysis.py`), which ClickHouse Cloud leaves unconstrained.
  ClickHouse then logs the statement, in `system.query_log`, in its server log and in
  `system.opentelemetry_span_log` (Cloud traces a share of statements), as only the
  number of characters it removed, and writes no `formatted_query`, which the cut does
  not reach. The printed SQL sets both first, for the session it runs in.
- ClickHouse itself leaves the password out of a logged `IDENTIFIED BY` it parsed. A
  statement it cannot parse is quoted as sent in its syntax error, which
  `system.query_log`'s `exception` column and the server log keep whatever
  `log_queries_cut_to_length` says. A line that quotes such a message through
  `error_line` (`server/core/ch_errors.py`), as `loom ch-setup`, `loom sql-access`, the
  client's replica-bound retry log and the analysis probe do, carries no password: it
  cuts out every `BY '<password>'` after an `IDENTIFIED` or after a password
  authentication type such as `sha256_password`, and the value of a named collection's
  `password` key.
- With `LOOM_CH_LOG_COMMENT_STATEMENT_DIGEST` on, `log_comment` carries a statement's
  shape and first 200 characters; a statement that carries a secret, or one run as the
  analyst, carries the literal-masked shape alone.
- An error raised inside a row policy quotes the policy, and ClickHouse logs that error
  in `system.query_log`'s `exception` column; the probe's unsigned read raises one on
  every table by design. So the key's two padded forms, the only places the key enters
  the HMAC, are written in the policy as `decrypt(encrypt(pad, key), key)` (AES-256-ECB),
  which ClickHouse evaluates to the pad and prints as `decrypt('aes-256-ecb', '[HIDDEN]')`
  in an error message, in `SHOW CREATE ROW POLICY` and, from ClickHouse 26.12, in
  `system.row_policies`. `decrypt` gives back the pad, so the policy computes the same
  HMAC-SHA256 that Loom signs a scope with (`sign_scope`).

The key is in ClickHouse's own access storage (on disk, or in Keeper when access is
replicated), in a backup of the access entities, in the distributed DDL queue of a
cluster that writes access `ON CLUSTER`, in `system.row_policies` up to ClickHouse 26.11,
which shows the policy's arguments in full there, and in any server log line other than
the statement line the cut shortens. All of these are read only by whoever administers
the ClickHouse host, who can read every row anyway, and by Loom's own user where it has
`SHOW ROW POLICIES`; that user can already open the sealed row.

**Why the model receives no ClickHouse credentials.** A ClickHouse login in the agent would
read every org, skip the request ledger and the exposure records, and keep no link to
the asker's token. The analysis op runs inside Loom's request path: the token is
verified first, the namespaces are checked as on any read, and the call is ledgered.

### Provisioning

The analyst user, its settings profiles, grants and policies are written with SQL,
never in a ClickHouse config file, which would put the key in the repository. A server
whose ClickHouse user has access management (the bundled ClickHouse's `loom` user, a
self-managed admin) writes them itself, and draws the secrets row when there is none and
it sees no analyst user, in the order the rules below give (the order of a write), so a
first install cut short is a row without a user, which the next boot finishes with the
stored key. Elsewhere an admin uses one of two commands:

- `loom ch-setup`, run as a user with access management, writes the entities under the
  rules below (it holds the lease and writes unless the stored version is newer than its
  own), so it is also the repair on a server that cannot write them. It draws the row
  only when there is none and no analyst user exists; over a lost row with the user
  still there, it refuses: until the rotation of [analysis key rotation](#analysis-key-rotation-limits), the recovery is
  to drop the analyst user and run it again.
- `loom ch-setup --apply-analyst-sql`, run in a server's environment (it writes that
  environment's `insights.query` caps and opens and seals the secrets with its
  `LOOM_JWT_SECRET`) with `LOOM_CH_USER` and `LOOM_CH_PASSWORD` set to a user with
  access management, applies only the analyst entities under the same
  lease and lost-key rules. It reads the native policy definitions for Loom's
  database before writing the policies and grants. The setup creates the analyst
  login on first use and keeps its existing password on later writes.

`loom ch-setup --print-analyst-sql` refuses with a nonzero result and prints no
statements or secrets. The setup verifies the live policy definitions before it
writes. General `--print-sql` prints database and reader preparation with a password
placeholder. Entity writes cut their query-log text and disable local statement
capture so policy expressions and passwords stay out of both logs.

The allowlist lives in code with the column comments that become the agent's catalog, so
the grants, the policies, the event views and the catalog come from one definition. The rules a write
keeps:

- **One writer at a time.** A write holds the cluster lease `analysis.entities`
  (`server/core/leases.py`), waiting for it when another holds it, and reads what the
  entities hold once it has it. `loom secrets reseal` takes the same lease.
- **Never over a newer build.** The analyst's main settings profile carries the stored
  version; a version names exactly one set of grants and policies (a unit test pins it),
  so a change to either is a new version. A build writes when there is no stored version
  or its own is newer, and at its own version only to repair (below) or as
  `loom ch-setup`, so during a rolling upgrade a build N-1 never narrows N's grants or
  loosens N's policies. N-1 keeps answering on N's entities: its statements that name a
  column N dropped are refused until the roll forward.
- **The order of a write.** The version is the last of the entities. The main
  profile's pins come after every policy, the canary's included, so a pin this build
  drops holds until no older policy is left, and before every grant, so a new pin is in
  force before the grant it guards. A first draw by a boot or
  `loom ch-setup`, made while no analyst user exists, stores the secrets row before it
  creates the user. A rotation, by the CLI or the printed SQL
  (both with [analysis key rotation](#analysis-key-rotation-limits)), is a short maintenance step that keeps analysis
  unavailable while it runs:

  1. It deletes the secrets row, which only decides what a rotation cut short looks
     like: a lost row, which `loom doctor` maps to `--rotate-analysis-key`.
  2. It sets the new password, so a statement that reaches a server holding the new
     password cannot sign in with the old one, wherever its key came from.
  3. It ends every statement the analyst is running
     (`KILL QUERY WHERE user = 'loom_analyst' SYNC`, `ON CLUSTER` where there is a
     cluster). That needs the `KILL QUERY` grant beside access management; the CLI
     checks for it before the delete and refuses without it. A statement ended this way
     answers `ANALYSIS_UNAVAILABLE`.
  4. It writes the policies and the rest of the entities under the new key.
  5. It waits for the new policies to reach every server, ends the analyst's statements
     again (a statement a lagging server started under its old policy keeps that policy
     until it ends), and then stores the new row, with ClickHouse's clock at insert as
     its stored time, which `loom secrets reseal` carries over unchanged. Where the
     admin user can read `clusterAllReplicas(<cluster>, system.row_policies)`, the CLI
     waits until each server's policy carries the new key: once it does, a new statement
     with the old key reads nothing there, whatever password the server still holds.
     When a server is unreachable, or has not taken the new key after ten settle times,
     it exits without storing the row and names the server; analysis stays unavailable,
     and a rerun once the server is back rotates again. Elsewhere, and always in the
     printed SQL, which cannot wait on a condition, it waits a settle time instead
     (`ch_analysis_rotation_settle_s`, a catalog setting, default 30 seconds), which the
     operator sets above the lag the deployment's ClickHouse shows for access changes.

  On a single server, on a cluster that applies access statements `ON CLUSTER` with
  `distributed_ddl_output_mode = throw`, and wherever the CLI confirms every server's
  policies, no answer is ever empty during a rotation: it is right or
  `ANALYSIS_UNAVAILABLE`. Where it can only wait the settle time and access replicates
  asynchronously (through Keeper, as on ClickHouse Cloud), a server slower than that
  could, once the row is stored, still hold the old policies: until it applies them, a
  statement it serves under the new key reads no rows or fails to sign in (never
  another scope's rows), a probe that reaches it answers `ANALYSIS_UNAVAILABLE`, and,
  after a leak, whoever holds the old key and password can read any org's allowlisted
  rows through it.

  `loom doctor` judges a rotation by the time stored with the row, against ClickHouse's
  `now()`, and always by probes: a few dozen signed reads, each on a new connection so
  that a load balancer spreads them. A probe that signs in reports the server it reached
  (`hostName()`); one that fails to sign in runs nothing and names no server. Where
  Loom's user can list policies, doctor also reads which key each server's policy
  carries: through `clusterAllReplicas(<cluster>, system.row_policies)` on a cluster (it
  needs the `REMOTE` and `CREATE TEMPORARY TABLE` grants and `SHOW ROW POLICIES`), or
  from the local `system.row_policies` on a single server. Within three settle
  times of the stored time, any failure is a server still applying the rotation, and it
  names a longer settle time. Past that:

  - Some probes pass and others fail: some servers are not applying access changes, an
    admin's problem, which it names (with the servers, where the policy read shows
    them) instead of `--live`, since a new rotation would not reach them either.
  - Every probe fails and the policy read shows every server on one key, the row's or
    another: no server is behind the others, so the row itself is stale, a rotation
    stopped after the password change with a row a reseal put back, and it names
    `--live`.
  - Every probe fails and the servers disagree: some servers are not applying access
    changes, an admin's problem, which doctor names with both groups of servers, asking
    to be run again once they agree; the rule above then decides the row.
  - Every probe fails and there is no policy read (Loom's user cannot list the policies,
    or cannot list every server's): the two causes look the same, so it names both.

- **The caps apart.** The caps are deployment settings, kept in a second profile of
  their own: every full write of the entities writes them (a boot's, a probe's repair,
  `loom ch-setup`, `loom ch-setup --apply-analyst-sql`), and a boot whose user has
  access management also writes them alone when the stored ones differ from its
  settings and the stored version is not newer than its own; nothing else does. Their
  own profile and digest keep them out of the version. They are read at boot, not live.
- **The operator's profile first.** With `LOOM_CH_PROFILE_ANALYST` set, the main
  profile's settings start with `INHERIT` of the operator's profile, so its workload,
  priority and other settings apply and every pin and cap Loom writes after it wins. The
  name is a setting, not part of the version: a write at the same version repairs a
  profile written without it, and the probe reads the analyst's enabled profiles and
  finds a missing one, which a write repairs. A profile that does not exist in
  ClickHouse fails the write with code 180, named as the setting's profile; a pin in the
  operator's profile that conflicts with Loom's (a `CONST` it cannot override) fails the
  write too, and analysis stays unavailable until the operator's profile changes. Every
  replica must hold the same value, or each repairs the profile to its own.
- **No granted table without its policy.** By default ClickHouse lets a user with no
  policy on a table read every row of it, so each policy is replaced in place, every
  other user's before the analyst's, before any grant is given; then every grant and
  role outside the allowlist and the canary is revoked, and then the allowlist is
  granted, since a table's revoke also takes the column grants under it; and a policy is
  never dropped: a table that leaves the allowlist keeps one that reads
  nothing.
- **The key never changes by itself.** The secrets row is drawn once, and every read of
  it, the one under the lease included, runs with the read-your-writes setting Loom uses
  across replicas (`own_write_reads` in `server/core/ch.py`). A replica reads the key
  from the row at each probe (with [analysis key rotation](#analysis-key-rotation-limits), before each statement); a
  rotation's `KILL QUERY` (the order of a write) ends the statements already running. A
  row that does not open, or is gone while the analyst user exists, answers
  `ANALYSIS_UNAVAILABLE` and is a `loom doctor` problem. Until [analysis key rotation](#analysis-key-rotation-limits)
  the recovery is to drop the analyst user and run `loom ch-setup` again; with it, the
  recovery is `loom ch-setup --rotate-analysis-key`, which runs from a CLI at least as
  new as the stored version, first proves its `LOOM_JWT_SECRET` is the deployment's
  against the root's own record in `loom.signing_keys` (refusing where none is
  recorded), and refuses while the analysis row opens; then, holding the lease, it draws
  a new key and password and does a full write of its own version under them, in the
  order of a write, storing the row at the version it read plus one, or at ClickHouse's
  clock when there was no row. Until the row is stored no replica has a key to sign
  with, so every replica answers `ANALYSIS_UNAVAILABLE`, and a run cut short leaves that
  state for the next run to finish. A rotation on purpose, after a key may have leaked,
  is the same command with `--live`, which skips the refusal for a row that opens and
  drops the row once the version and root checks pass, so analysis is unavailable for
  the length of the run; a replica that still holds the old password gets an
  authentication failure, which answers `ANALYSIS_UNAVAILABLE` too.

A replica probes the analyst user at boot and then every `ch_analysis_probe_interval_s`
(a minute by default), in the background, as the analyst itself, so the probe needs no
access management:

A signed read of `loom.analysis_canary`, whose one row sits in a reserved scope (the
empty org and namespace, which `insights.query` refuses as a request's scope) under a
policy with the same key, must return that row: the policies accept the key. A refused
login is named as one: the analyst user does not exist, or its password is not the one
the replica holds. A write never changes an existing user's password, so dropping the
user lets the next write create it. Any other error is named by its code, or its kind
when it has none, never as a key the policies refuse.

After that check, a stored entity version newer than this build's skips the remaining
catalog and grant checks: the newer build checks its own entities. A current, older or
absent version continues with these checks:

- a signed read of each allowlisted table in the probe's empty scope (the empty org and
  a namespace one character longer than any call may name, so no row sits in it and the
  read takes a granule or so however large the table) must count no rows: no extra
  policy widens what the analyst reads (under the server default a table with no analyst
  policy counts rows too, which a write repairs; a write is never made over a permissive
  policy Loom did not write, which is named instead). The canary's scope would not do:
  the deployment's own [outbound host](security.md#outbound-hosts) refusal rows sit in
  it, and a count there would read every one;
- a `system` table, and a column outside the allowlist (`memory.value`), must be refused;
- an unsigned read of each allowlisted table and of the canary must fail for want of
  the scope settings (the table has a policy that reads them), and the analyst's own
  `SHOW GRANTS` must name nothing but the allowlist and the canary.

A failed check answers `ANALYSIS_UNAVAILABLE`, which no client resends, and is a
`loom doctor` problem. Every ClickHouse answer that is not a clean probe is a finding, a
statement's own cap included (a count in the probe's empty scope that hits one was not
narrowed to nothing by a policy), and a repair that fails keeps the finding it was for:
a replica whose problem no write could fix answers `ANALYSIS_UNAVAILABLE` with the
problem in `loom doctor`. A probe that got no answer at all (a dropped connection, a
client-side wait that ran out, the pool or the lease held elsewhere, the analyst's
concurrency cap, a server short of memory) is no pass either: it keeps a finding, and
leaves a replica that was serving or starting answering `OVERLOADED`, which a client
resends after 5 s, as does a statement that finds ClickHouse short of memory. No replica
serves on a check that has not passed; past three probe intervals with no answer,
`/v1/health` and `loom doctor` name it while the replica keeps answering `OVERLOADED`.
`/v1/health` answers without a token, so the problem it shows is Loom's own text: a
ClickHouse error shows as its code and error name, with what it means for a cause Loom
knows (a password the server's rules refuse, a missing privilege); the password gets its
own fix, every other cause the default (except a finding a write repairs on a server that
cannot write, below), and an error without a code shows its kind. The driver's text and
the names of policies and databases go to the server log, and the 503 a caller gets
names no cause. Unless the stored version is newer than its own, a replica
that writes the entities itself writes them again under the lease after a check failed
with a definite answer that a write repairs: a table without its policy, a canary under
another key (with [analysis key rotation](#analysis-key-rotation-limits), checked again once three settle times have
passed since the row's stored time, as `loom doctor` does, since a server still applying
a rotation looks the same), a grant outside the allowlist. A policy Loom did not write,
which a write cannot remove, is left to an admin: `loom doctor` reports it, and the
server log names it where Loom's user can list policies, or the table that admits rows
in the probe's empty scope where it cannot. The canary shows only that its own policy has
the key; a single table's policy under another key, which only a hand edit leaves, shows
as empty answers from that table.

On a server whose `LOOM_CH_USER` cannot manage access entities, a finding a write
repairs adds that the server never writes the analyst user, and its fix names an admin's
two ways: give `LOOM_CH_USER` access management, so the next probe writes the analyst
user and later builds keep it current, or run `loom ch-setup --apply-analyst-sql` in a
server's environment, with `LOOM_CH_USER` and `LOOM_CH_PASSWORD` set to a user with
access management, now and again after each upgrade and each change to the
`insights.query` caps. The probe flags neither an older stored version nor changed caps,
so an upgrade or a caps change can need it with no finding.

Between a policy dropped by hand and the next probe, ClickHouse by default lets the
analyst read every row of that table. The ClickHouse that Loom configures itself (the
bundled ClickHouse in Compose and the chart's development ClickHouse) sets
`access_control_improvements.users_without_row_policies_can_read_rows` to false, under
which a user with no policy on a table that has policies reads nothing, while the
permissive `USING 1` policy keeps every other user reading. Every other server,
ClickHouse Cloud and a self-managed one included, keeps the default and has that window,
one probe long.

### What it can read

The allowlist covers metadata, not content: the identity tuple, keys, kinds, versions,
timestamps, counts, statuses, op names and latencies, from the memory, conflict, usage,
document and request-ledger tables. Memory values, document text, chunks, prompts,
search queries and ledger arguments are left out, a call's result count and exception
class aside ([the event columns](#the-analysis-op)); a question about content goes through
`memory.search`, `memory.ask` or `knowledge.search`, which apply their own scope and
sensitivity rules. A document's row carries its `tags`, `source_link` and `dated_at`, so
a statement counts a namespace's documents per tag, per source link or per month; its
`metadata` and `content_preview` are left out with the text. The rows are ClickHouse's
copy: under the Postgres memory authority a statement can miss a commit ClickHouse does
not hold yet ([knowledge documents](storage-authority.md#knowledge-documents)). The
allowlist admits a table only when what the
[erasure saga](memory-architecture.md#erasure-saga) removes from it is gone for the
analyst too: its policy filters out the rows the saga tombstones (the table's `live`
filter in `server/insights/domain/analysis.py`), the saga deletes or scrubs its rows in
place (as `agent_events.scrub` does), or the census lists it as holding no memory content. So a
statement after an erasure cannot read what it removed.

A statement can read named document sets as tables `docs_<name>`
([document sets](../reference/sql-surface.md#document-sets)), which leave this boundary as
it is. A set holds no text: each member is a document's address, title, tags, link and
dates. Loom resolves a set before the statement runs, as the service user on behalf of
the caller, through the reads and checks of a `knowledge.search` ordered by date, so it
holds only the namespace's documents and the mirrored copies the caller may read. The
analyst user then reads the set as a table sent with the statement or as a query
parameter, under the same profile and row policies, and holds no grant for it.

### The catalog

`insights.catalog` returns the allowlisted tables, their columns, types and
comments, and the notes a correct query needs: which tables hold one live row per key
and which one row per event. It is generated from the allowlist, so it never names a
column the user cannot read, and it leaves out the probe's canary.

### Limits, fairness and the ledger

A statement runs under the caps the profile pins as `MAX`: execution time, rows read,
memory and result rows, each a setting in the catalog. A statement over a cap fails with
the cap it hit and how to narrow the query. Every org's statements run as the one
analyst user, so fairness between orgs comes from Loom: `insights.query` and
`assistant.ask` each get their own rate-limit class (`server/core/ratelimit.py`; the
chat route draws from `assistant.ask`'s), so neither spends the budget of the ops filed
under `default`, and the profile's `max_concurrent_queries_for_user` bounds the analyst
user's share of ClickHouse. Each replica also runs at most that many statements across
orgs at once, and at most a set number per org (a catalog setting, default 2). The
per-org limit is per replica, so one org can hold that many times the replica count; with
the defaults (8 for the user, 2 per org) an org holds half the share on two replicas and
all of it on four, and a deployment with more replicas lowers the per-org setting or
raises the user's.

The probe runs as the analyst too, so with the user's cap of statements running,
ClickHouse refuses the probe's with code 202. The probe sends a refused step again every
quarter second for up to one probe interval, and while it waits its replica admits one
statement fewer, so the next of the replica's own statements to finish leaves it the slot.
Only a refusal that outlasts the interval counts as no answer.

The analyst's statements share the serving compute unless `LOOM_CH_ANALYST_HOST` names
another: then every statement run as the analyst, the probe's and each `insights.query`
statement, goes to that host over a client of its own with one slot past the analyst
user's concurrency cap, for the probe's statement, while the entity writes and every
other read and write stay on `LOOM_CH_HOST`. The host must share storage and access
entities with the serving one (a second compute group on the same service), since the
entities are written there once and the analyst reads the same tables. When that host
refuses the analyst's login, the probe tries the same login on the serving ClickHouse: one
it refuses too is a missing user or another password, which the probe's write repairs on
both; one it accepts is a finding that names the setting, and the probe writes nothing for
it. A host
that does not answer makes `insights.query` answer 503 `BACKEND_UNAVAILABLE`, and
`OVERLOADED` until a probe reaches it, both of which a client retries; the calls queued
behind a failed connect fail with it rather than each trying the host again, and Loom
never falls back to the serving compute.

Each call writes one `agent_events` row with its row count and latency (identifier keys
in `server/observability/event_args.py`) and the statement's digest and length. The
`sql` argument joins the ledger's text keys, which record a digest, never the text; a
restricted namespace drops text keys from the ledger, so the op also records the digest
as `sql_digest`, an identifier key. A `sql` citation binds to the statement a
request-owned call that ran returned, else the SQL it sent
([citing a document-set statement](#citing-a-document-set-statement)). The analyst profile
holds `log_queries_cut_to_length = 1` and `log_formatted_queries = 0` as `CONST`, so
`system.query_log`, the span log and the server log record each statement the analyst
runs without its text: its user, timing, rows read and settings, the scope and its
signature among them. A signature reads rows only with the analyst's password, for its
own query id, until its expiry. A statement ClickHouse refuses is logged with its error
message, which can quote the whole statement (an unknown column's error quotes the query
it was looked up in, the caller's statement inside the wrapper), also for a restricted
namespace whose ledger drops the text; ClickHouse Cloud pins `log_queries_min_type`, so
the error rows cannot be left out. Each probe adds error rows to `system.query_log`: one
for each allowlisted table and the canary (the unsigned reads) and one for each read it
expects refused. The deploy delta leaves the analyst's statements out of its shapes. The
rows a statement returns are stored nowhere; an error can quote a value it failed on,
which ClickHouse's logs keep ([stored data](#stored-data-and-erasure)).

## Isolation proof

The operation transport and database analysis-user checks remain the authorization
boundaries. Native runtime fixtures must cover scope replacement, token revocation,
model-selected tools outside the roster, forged citations, interrupted streams and
required private delivery. Mocked tests do not establish a deployed provider or a
real database boundary; those integration checks require an isolated admitted stack.

## Analysis key rotation limits

The analysis-key rotation described in the analysis sections is a separate design,
not a capability added by the native model runtime. Existing recovery procedures and
maintenance limits continue to apply. The native runtime changes no database-user
provisioning or rotation algorithm and does not establish a rotation integration test.

## Deployment

The assistant runs in the Loom web image. `LOOM_ASSISTANT_ENABLED` enables it, and
`assistant.nativeEnabled` renders the setting in Helm. Paid answers require an explicit
native provider and model with a completion price. Provider credentials and gateway
transport use the existing Loom mechanisms. No additional service, ingress peer,
container image or database is rendered. See [operator steps](../operations/assistant.md).

## Answer feedback

An answer that streamed whole leaves one record in `loom.answer_feedback`, so a person can
label its run (`assistant.feedback.submit`). The record keeps the SHA-256 of the answer's
text, the namespaces it read (home first), the memories and documents it cited that one
of its reads verified and that the answer still carries once the outbound screen ran (at
most 64, each with its version or revision and, for a document `knowledge.get` served,
the copy's id), its audience, and its asker: an answer the screen withheld records no
item, nor does a citation it left out or masked. It keeps no text of the question or the
answer. The record is written after `loom.citations` and before
`loom.done`, whose completion, like the completion of the whole chat response and of
`assistant.ask`, carries `feedback_recorded`, true once the server confirmed the record
stored, and `feedback_note_chars`, the characters a note may hold then. A client that
labels the run once `loom.done` arrives finds the record. `false` means the server did not
confirm the record, so a label on that run may answer as missing; a server that predates
answer feedback sends neither field. A mirrored answer and an answer whose asker the
directory could not fold to one person are never recorded. Nor is an answer an erasure
may have passed: an erasure of a user, or of a namespace the answer read, that had not
finished when the request arrived, or finished since (`unfinished_since` on the erasure
ledger), may already have run its step for the table, and a row written then would keep
what it erased. An erasure ledger that cannot be read leaves the answer unrecorded too.
An answer whose write failed or was not confirmed within two seconds
reads `false`, though a write that reached the store before the wait ended may still be
stored. Every unrecorded answer but a mirrored one counts in
`loom.answer.record_failures`; an answer that failed or was refused is neither recorded nor
counted.

A label is one of `correct`, `partly_correct`, `wrong`, `unsure` and `retracted`, with an
optional note. Who labels comes from the credential alone, never the body: the person it
stands for, folded onto one spelling as a knowledge report's reporter is, else the token's
own principal, stored as `automation`. The stored actor is the credential's principal as
every write names it: a delegation token's is a process acting for its person, never the
person. A directory that ties the token to two accounts refuses the label (403); one that
cannot be read refuses it with a retry (503). A caller may label a run it asked (by the
same token's principal, or as the same person with any token), a run whose audience holds
it, or a run whose home and every namespace it read it reads now as a viewer. Any other
run, a run of another org, a run past retention and a run no record names answer alike,
as missing (404).

The asker and audience paths depart from the rule that an operation addressed by an
org-wide id admits only a caller who holds its role on the row's namespace: a person who
asked an answer, or for whom it was read, labels it with no role on its home namespace
now. Both facts come from the stored answer row, never from the request, so a run id
cannot be probed this way: any other caller gets the 404 of a missing run. The label is
filed under the home namespace, holds only the labeler's verdict and own words, and the
reply returns nothing of the row. So a person can still label an answer they asked
after their role changes, and an answer read for an audience they belong to, which was
served to them. The call's ledger row is filed under the home namespace, and that
namespace's history rules judge the call before the label is stored, only once a viewer
check of the caller on the home namespace passed. That check runs last, after the asker,
audience or other-namespace checks admitted the caller: an asker or audience member it
refuses still labels, and the call is filed under no namespace and judged by no
namespace's rules. An asker or audience member whose check there cannot be verified,
because a grant read failed, is refused with a retry (503): filed under no namespace,
the label would skip the rules that may deny it there. Any other caller whose check
cannot be verified gets the 404 of a missing run. So a team's ledger and rules see only
the calls of callers its namespace admits.

Each labeler keeps one label per run:
a newer label replaces the earlier one, and `retracted` takes no note. The operation keeps
no stored answer for a keyed call (`replays` false): the asker and audience paths admit the
caller on no namespace a repeat could be checked on, so a repeat runs and the handler
decides it again; a repeat after a close stores a newer label, which waits again when it
is a report. The label copies
the answer's hash and the namespaces it read, and keeps the fingerprint of the online
judge's definition in force when it was stored, so a label is read against the answer
and the judge it saw.

A note is trimmed and bounded by `answer_feedback_note_chars` (default 2,000, at most
8,000; 0 refuses every note), refused with 422 `note_too_long` and the `limit`. Rows
expire `answer_feedback_retention_days` after the answer (default 365); every read also
keeps a row within the live setting, so a lowered one applies at once. A user erasure
deletes the rows that name the user: their labels and the answers they asked, and an
answer whose audience is that user. A namespace erasure deletes every answer asked in the
namespace or reading it, with its labels, so no row keeps an erased namespace's name or
item keys. MCP does not serve the operation: an agent's label would read as a person's.

### Listing answer labels

An admin of a namespace pages its labelled answers with `assistant.feedback.list`, newest
first, 50 a page by default and at most 200, with a cursor bound to the namespace. The
window is the 30 days before `until` (default now) unless `since` is given; a list asked
for one `run_id` opens on the whole retention, so a link to an older answer still finds
it. Each answer gives:

- the label it counts: among the labels not `retracted`, a person's outranks
  automation's, which outranks the online judge's, and within each the latest counts.
  `labels` and `labeler_kind` filter on that label, so an answer a person marked
  `correct` is not listed under `wrong` because automation said so;
- every labeler's latest label, newest first, with the labeler, its kind, when it was
  stored, the judge fingerprint in force then and whether it is closed. A judge's label
  carries its answer's record time instead of the time it was graded, since the erasure
  census counts it by that time, so it sorts as old as the answer;
- the memories and documents it cited, each version once in citation order, but only in
  namespaces the caller reads now; the others are counted in `cited_hidden` and never
  named;
- how many namespaces it read, never their names, since an admin of the namespace may not
  read them.

Notes come only with `include_notes`, and a note shows only to a caller who reads every
namespace the answer read, each checked as a viewer through the request's gate. Any other
caller gets the label with an empty note and `note_withheld: true`; a label with no note
is never marked withheld. A check that cannot be verified withholds the note or hides the
item and adds `identity: answer_reach_unverified` to `degraded`. A list without
`include_notes` returns no note.

The [run's reads](../features/runs.md#run-reads-and-parent-runs) take every namespace the
list serves from: the listed namespace, the namespace of each cited item shown and, for an
answer whose note is shown, every namespace the answer read, since a note can repeat what
the answer read there. A later write in the run is labelled for those namespaces, so a
note's text does not reach a reader of the listed namespace alone.

The list cannot keep people's notes to an audience or to a read scope below the
namespace, so the gate refuses both before the handler runs, as it refuses the
`knowledge.reports` operations. A call for an audience other than the caller, named in
the body, the `X-Loom-Audience` header or the token's claim, gets 403
`audience_unsupported`; a token whose read scope is below the whole namespace gets 403.
MCP does not serve the operation: an admin reads answer labels outside the chat.

## Online answer judge

The online answer judge grades a sample of finished, recorded answers with a model of
another family than the assistant's, and stores its verdict as one more label of the run.
It is off by default (`answer_judge_sample_rate` 0) and grades nothing until it is ready
([Calibrate the judge](#calibrate-the-judge)).

**Sampling.** An answer is sampled when the first 8 bytes of the SHA-256 of its run id,
as a share of 2^64, fall below `answer_judge_sample_rate`, so a run is in or out of the
sample on every replica. Only an answer whose record was stored is offered: a mirrored
answer, an answer that failed and an answer with `feedback_recorded` false are never
judged. A sampled answer waits after delivery on a bounded queue of 200 in the memory of
the process that served it ([queues drained in the server process](../reference/workers.md#queues-drained-in-the-server-process)),
holding its question, its text and its evidence there only: they reach no log or stored
row, and a model-call span records them only under capture consent `all`, as for any
content stage. The evidence is the excerpt of each item a verified citation of the answer
names, in citation order, then of every other item the answer's tool calls returned before
the last check of its text, in call order, so a read a
[correction turn](#the-correction-turn) ran for a first text the answer kept gives none;
an item with no text takes no slot. A full queue drops the answer, and shutdown drops the
backlog; both are counted.

**Checks.** The worker grades an answer only after these pass, in this order, and uses
none of its text before the consent check:

1. the sample rate, read again, so a rate set to 0 skips what is queued;
2. capture consent `all` on every namespace whose text the judge's calls carry, the most
   restrictive level among them: each namespace the answer read, and each namespace, of
   its org or another, whose text its tool calls returned, such as a code namespace; text
   of no single namespace, such as a mirror's documents, reads `off`, as does a level
   that cannot be read;
3. readiness, below;
4. every live replica runs migration 442, whose erasure deletes the judge's rows;
5. spend left: after this process's pending cost events are flushed, the judge's spend in
   the answer's home namespace today stays under `answer_judge_cap_share` (default 0.05)
   of the namespace's daily model cost cap; a spend that cannot be read counts as over,
   and a namespace with no daily cap leaves the judge bounded by the sample rate alone;
6. the answer's record still holds this answer, the same text hash.

**Grading.** Each criterion is one blind call: `supported` (the evidence backs the
answer), `answers_question` and `conclusion_first`. Each call sends that criterion's
system text and the same user message, built from the judge's user template alone: the
question (cut to 8,000 characters), the answer, and at most 10 excerpts of at most 600
characters each. The message never names the asker, the answering model or what the
answer's own checks found. A reply's `verdict` is `yes`, `no` or `unknown`; any other
reply reads `unknown`. An answer whose estimated input passes
`answer_judge_max_input_tokens` costs no call. The calls go to `answer_judge_model` alone,
through its own client with no fallback model, at the `answer_judge` output budget, as
JSON. They are the org's calls for the asker, and their cost is booked as
`worker.answer_judge` in the home namespace, failed calls included. Each call is judged
by every namespace whose text it carries, as the answer's own turns are, so a restricted
one holds a call to a plain-HTTP or keyless endpoint that is neither loopback nor listed
in `model_endpoint_insecure_allowed` before anything is sent. A provider error, an org
whose model calls are held or a held call writes nothing.

**Scoring.** The scoring table labels the verdicts by its first matching rule: `unknown`
when `supported` or `answers_question` is `unknown`, `wrong` when `supported` is `no`,
`partly_correct` when `answers_question` is `no`, else `correct`. `conclusion_first` is
reported and never changes the label.

**The row.** The answer's record is read again after the calls, and an answer erased
while they ran writes nothing. Otherwise the judge writes one `judge` row: labeler
`judge:<fingerprint>`, `labeler_kind` `judge`, the label, each criterion's verdict and the
fingerprint, with the record's `answered_at`, `ts`, retention, asker and namespaces read,
actor `process:answer-judge` and source class `derived`. It replaces the same judge's
earlier row of the run and expires with the record. Since it names the asker and the
namespaces the answer read and shares the record's `ts`, a user erasure of the asker and a
namespace erasure delete it with the answer, and the erasure census counts it exactly when
it counts the record. Among an answer's labels the judge's counts last
([Listing answer labels](#listing-answer-labels)). The judge opens no report draft,
credits no citation and changes nothing else.

**Readiness.** The judge is ready when server-side LLM jobs run (`LOOM_LLM_PROVIDER` is
not `none`, even though the assistant still answers on its own provider),
`answer_judge_model` is set, its provider's API key is set (without it the client is the
offline stand-in), its family differs from the assistant model's, and
`answer_judge_calibration` holds a trust snapshot for the judge fingerprint in force that
passes the trust thresholds. A family is read from the model's bare name, after a route
prefix such as `bedrock:` and any region or vendor prefix: `anthropic` for a name starting
with `claude`, `openai` for one starting with `gpt`, `o1`, `o3`, `o4` or `chatgpt`, and
otherwise the provider the model runs on. Two families served under one provider count as
different only when one of the bare names starts so: two other models on `bedrock` read as
one family. While the sample rate is above 0 and the judge is not ready, Health shows
`answer_judge_unready` with the reason and its fix. The `answer_judge` block of
`/v1/health` gives whether the judge is on and ready, the reason, the fingerprint in
force, the sample rate and this process's queue and counts. `loom.answer_judge.judgments`
counts answers by `outcome` and the `reason` one was skipped.

### Calibrate the judge

A judge fingerprint names the judge model, its prompt, rubric and scoring files, its
user template and its two budgets; a change to any of them is another judge, which needs
its own calibration. Calibration runs `bench/judge_calibration.py` from a source checkout
of the Loom release the deployment runs (a chart or image install does not ship
`bench/`), after `uv sync`, with network access to the deployment's `/v1` and to the judge
model's provider:

1. Set `answer_judge_model` to a model of another family whose provider key is set,
   leaving the sample rate at 0, and read `answer_judge.fingerprint` from `/v1/health`.
2. Keep a labelled set outside Loom, which stores no question, answer or evidence text.
   The answers file is JSON lines, one object per answer with five keys:
   - `answer_id`: the answer's run id (`run_id` on `assistant.ask`, `id` on the chat
     stream, `run_id` in `assistant.feedback.list`), or any id of at most 128 letters,
     digits, `.`, `_`, `:` or `-` for an answer from elsewhere;
   - `cohort`: a name that groups answers, such as the namespace or the kind of question;
   - `question` and `answer`: the texts as the person saw them, copied from the
     conversation;
   - `evidence`: a list of excerpts, first the text of each cited item at the cited
     version in citation order (`assistant.feedback.list` with `run_id` names each cited
     item and its version; `knowledge.get` with `revision` and `memory.history` read it),
     then other text the answer's tool calls returned; at most 10 items of at most 600
     characters, and the run names a line that passes them.

   People's labels on the same `answer_id`s come from a labels file, or from Loom with
   `--labels-from loom` when the ids are run ids.

3. Judge the set, then measure the judge against people's labels. The first run is dry:
   it prints the fingerprint, which must match the one Health shows (pass
   `--max-input-tokens` and `--max-output-tokens` when the deployment changed the
   judge's budgets), and the most the run can cost.

   ```bash
   .venv/bin/python bench/judge_calibration.py --mode online-judge --answers answers.jsonl \
       --judge-model <model>
   .venv/bin/python bench/judge_calibration.py --mode online-judge --answers answers.jsonl \
       --judge-model <model> --paid --max-spend-usd 20 --out judgments.jsonl
   .venv/bin/python bench/judge_calibration.py --mode snapshot --judgments judgments.jsonl \
       --labels labels.jsonl --out snapshot.json
   ```

4. Store the snapshot, then turn the judge on:

   ```bash
   loom settings set answer_judge_calibration "$(cat snapshot.json)"
   loom settings set answer_judge_sample_rate 0.1
   ```

A snapshot that fails its thresholds is written all the same and leaves the judge
unready (`calibration_failing`); one for another fingerprint leaves it unready as
`calibration_mismatch`. [Judge calibration](../benchmarks/methodology.md#judge-calibration)
describes the mode and the snapshot.

## Quality trail

Every answer whose checks ran, a mirrored one aside, puts five figures on its
`assistant.ask` ledger row, on the op and on the chat route alike, however the request
then ends (a client that leaves after the checks, for one):

| Arg                  | What it holds                                                                                                                                                                                |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `out_support`        | the answer's [support](#support) as the model wrote it: `supported`, `unsupported`, `unchecked` or `none`                                                                                    |
| `out_abstain`        | `true` when the answer holds the abstention sentence                                                                                                                                         |
| `out_check_failed`   | `true` when a citation failed its check or the answer names an operation or setting the build neither serves nor documents                                                                   |
| `out_words`          | the words of its prose, fenced code and citations left out; words joined by an apostrophe or a hyphen count once                                                                             |
| `out_long_sentences` | its sentences of more than 30 words, a fixed bar and not a setting; a sentence ends at `.`, `!` or `?` before a space and at a line break, so a heading, a table row or a list item ends one |

An answer held for the [outbound screen](security.md#outbound-screen) is graded as the
model wrote it, before the screen runs, as its row's search count and coverage are: the
trail and `loom.answer.support` measure the model's answers, and `out_outcome` the answer
as sent. A row whose answer lost its one verified citation to the screen carries
`out_support` `supported` with `out_outcome` `ok_unsupported`, and one whose answer the
screen withheld, `out_outcome` `no_answer`. An answer that ends before its checks run (a
provider error, the deadline, the output bound) has no trail and is not counted. A
mirrored answer has none either: its checks run as private work, which puts nothing on
the row's bag and records no metric. The figures are counts and closed words, never text.
`loom.answer.support` counts the same answers by `grade`, `check_failed` and `abstain`,
with no namespace or org attribute.
`loom.answer.feedback` counts the labels written, by `label` and `labeler_kind`.
`loom.config.changed_at_seconds` is the later of this build's first start among the live
processes and the newest live-settings override; a process with no live read of the
heartbeat rows, such as the workers child, reports nothing, so its own start is never read
as a change. A restart that removes the build's oldest live process while every other
process of the build started within the day does read as one: a node drain, the oldest
replica's eviction while the others are new, or any restart of a single replica.
`LoomAnswerQualityShift` fires when, within a day of that change, the 24-hour
share of answers that are unsupported or have a citation or name that failed its check
rises above the chart's `answerTrailShiftRatio` (1.5) times its share over the 7 days
before. The 24 hours hold the hours before the change, so a doubling fires about 12.5
hours after it ([runbook](../operations/alerts.md#loomanswerqualityshift)).

During a rolling upgrade a build that writes no trail leaves its rows without the five
args, which a reader takes as unknown, and exports neither counter nor gauge: the share
covers the processes that write the trail, and the change is their first start.

### Review drafts and answer reports

A person's `wrong` opens a review draft on each memory and document the answer cited that
one of its reads verified at a known version: an open `incorrect`
[knowledge report](knowledge-reports.md) in the namespace that holds the item, at most 16
a label. Each draft is filed under the server's own actor `process:answer-feedback` with
`source_class` `derived`, and with the labeler as its reporter, so the labeler finds it
again and a user erasure removes it. Its problem text names the run and where a note can
be read, never the note or the namespace the answer was asked in. An item is skipped when
the labeler does not read its namespace now, when that namespace's history rules deny the
call, or when a read of it now no longer finds the cited version (or the cited copy of a
document). The rules of an item's namespace judge the call as a write, since the draft is
written there: rules that cannot be evaluated refuse the draft, as they refuse a report
filed there, also in the namespace the answer was asked in, whose rules admitted the
label itself as a viewer's call. Each namespace is judged once a label, so a denial
skips every item in it. The same label repeated files nothing new, as the problem text
is the same.
The submit answers `drafts_opened`, how many drafts it filed or found on the items it did
not skip; a skipped item counts none, even when an earlier submit filed its draft.
Automation's and the judge's labels open none.

A person's `wrong`, `partly_correct` or `unsure` with a note is an answer report: it
waits in the home namespace's worklist (`namespace.worklist` kind `answer_report`, listed
to its admins, each entry keyed by the run id with the labeler as `ref`), and the submit
answers `answer_report: true`. `assistant.feedback.list` marks such a label `waiting`, and
`open_only` lists only the answers that hold one, over the whole retention, so a report
older than the default window is still found. An admin closes one with
`assistant.feedback.close`, which writes a closed copy of the label; the close needs an
admin of the home namespace who reads every namespace the answer read, as the note shows
only to such a caller. A caller who holds admin on no namespace is refused by the op's role
gate (403 `AUTH_INSUFFICIENT`) before the run is read, so the refusal names no run. An
admin of other namespaces only, and a caller of another org, is answered as for a label
nobody recorded (404). An admin of the home namespace has the call filed under it, and
its history rules judge the close before anything else is read. Such an admin who does
not read every namespace the answer read is refused with 403 `note_unreadable`, naming no
namespace; one whose grants on such a namespace could not be read is refused with a retry
(503). A close of a label that does not wait answers `closed: false`. The closed copy
keeps the label's note and stamp, so a close is refused with 409 `ERASURE_RUNNING` while
an erasure that deletes the label (of its labeler, of the home namespace or of a
namespace the answer read) is unfinished or has finished since the close began: a close
never writes back a label an erasure removed. A newer label by the same labeler replaces
the closed one and waits again when it is a report. MCP does not serve the close: only a
person settles a label.

## Stored data and erasure

Live answer state consists of request-owned tasks, bounded messages and receipts. It
is discarded when the request ends. A disconnected request is not resumable. No live
cancellable state is put in an analytical table. Existing request and cost ledgers,
audit and exposure records keep their current storage and erasure rules. The one table
the assistant writes is `loom.answer_feedback`, an answer's record, its labels and the
online judge's rows, which holds no text of a question or an answer
([Answer feedback](#answer-feedback), [Online answer judge](#online-answer-judge)); there
is no identity database.

A provider that caches the answer loop's prompt prefix ([Prompt caching](#prompt-caching))
holds the instructions, the tool descriptors and, for the turns of one answer, its
messages, read results included. Loom cannot delete that copy; erasure does not reach
it. On the `anthropic` and `bedrock` routes the provider caches only what Loom marks, and
keeps it at most for the lifetime the marker asks for (`assistant_prompt_cache_ttl`, five
minutes or one hour after the last read); `assistant_prompt_cache` set to false sends no
marker. The `openai`, `vertex` and `local` providers cache a stable prefix by their own
rules and for their own lifetime, which no Loom setting turns off or bounds. Where a
residual copy is not acceptable, pick the route by its provider's caching terms, and on
`anthropic` or `bedrock` set `assistant_prompt_cache` to false.

A corpus answer's catalogue cards and its namespace's guide are kept in the process's
memory for at most 60 seconds ([corpus context](#corpus-context)), in no table. A
namespace or source erased within that minute can still shape the context of an answer
that starts before the entry expires; the guide itself is erased with its namespace.

Caller-held dashboard history is still managed by its existing protected session
rules. External chat archives stay outside Loom; the offline history converter checks
owner bindings and retains stable conversation, message and parent identities. It
produces caller-held data for the existing history input, not a second server store.
Retained provisioning metadata and database volumes are not erased by a code upgrade.

## Model and cost

OpenAI and Anthropic use the shared guarded HTTP model pool; Bedrock uses a signed
Converse stream through that pool. The Anthropic route sends document reads as
search-result blocks with native citations ([Support](#support)); every other route
sends each tool result as text. An answer keeps the provider and model it started with
for all its turns, so a live change of either applies from the next answer. Vertex AI
calls `streamGenerateContent` through the same pool ([Vertex AI](llm-architecture.md#vertex-ai)) at the project and location in
`LOOM_VERTEX_PROJECT` and `LOOM_VERTEX_LOCATION`, using Google Application Default
Credentials, and is priced under its `vertex:<model>` key. Bedrock and Vertex AI
refuse while model calls must go through the inference gateway. The fake route is
explicit and offline. Real
providers need configured credentials and a known price. `assistant_price_model`
names a price-table reference for an alias; its operator must verify that rate for
the selected route. A `local` server Loom sends no credential (no workload token, no
userinfo, no customer header) at a host `LOOM_INFERENCE_GATEWAY_HOSTS` does not list is
priced at the $0 `local` entry, and so are an answer's tool calls to its Chat
Completions path that carry no credential; a keyed call there (another provider on a
shared router) or an embeddings call is priced by its body. Behind the gateway it needs a
price like any route. A model merely named `local` elsewhere reports as
`<provider>:local`, which has no price. Usage records preserve cache reads and both
cache-write TTLs; reasoning tokens remain unknown when the provider does not report
them. No default temperature or speculative 400 negotiation is sent, and a reasoning
effort only when the answer asks for one ([reasoning effort](#reasoning-effort)).

Bounds cover total time, model steps, tool count, context bytes, tool result size,
answer size, per-turn output tokens, total tokens and model cost. Each model turn
reserves an upper estimate before sending. A failed request with incomplete usage
retains the reservation as an estimate, not fabricated tokens; its ledger arguments
mark `out_cost_estimated` and `out_model_usage_status`. Reported usage is charged once,
including failures after usage arrived.

Host context and model-selected tools share the answer's remaining cost allowance.
The shared model HTTP sender reserves a priced upper bound before every provider
send, including retries and redirects; a redirect the sender follows releases its
hop's reservation, and the request it leads to is reserved and booked. Only text inputs use the serialized-byte
input bound; image, audio, document and provider-owned tool payloads refuse.
Serialized request bytes bound text input tokens;
the output cap and largest cache-write rate bound completion cost. Unpriced models,
unbounded output and protocols without a bounded price refuse before dispatch.
Prices are specific to embedding or completion protocols and to the provider route;
a completion rate cannot admit an embedding or a native provider alias. Offline
fake-model prices cannot authorize an HTTP inference send. Built-in
LLM reranking uses the completion reservation. External reranking and native
embedding routes without a configured price contract refuse before sending.
Authentication token exchange is separate from inference. A swallowed tool refusal
still refuses the answer.

Tool reservations remain charged to the answer allowance after failure or
cancellation. Reported charges remain on the tool's own ledger row; sends without
reported usage leave reservation estimates on the answer ledger, with no invented
token counts. A reported charge settles the latest send, so a model client reports
each reply before it sends again. Known charges are never reported a second time.
Reservations are conservative and can refuse further work before actual reported spend
reaches the ceiling. A zero cost ceiling refuses calls.

### Prompt caching

Every answer sends one of two prefixes, as the catalogue of its set decides: outside
corpus mode the default tool roster in registry order, then a system block of the
instructions alone, followed by a line saying the catalogue could not be read when it
could not; in [corpus mode](#corpus-mode) the corpus roster, then a system block of the
instructions, the corpus block, the catalogue and the guide
([corpus context](#corpus-context)). An answer that offers
[live operations](#live-operations) adds `live.query` to either roster and their block to
the end of either system block. What differs per question or answer comes after
it: the caller context line opens the final user message, before the question, and the
current time ends it. The catalogue lists what the caller may read, so it differs only
between callers whose reach differs. The descriptors are built once per answer and sent
unchanged on every turn, so the prefix is byte-identical across turns and across answers
of the same mode that read the same catalogue on the same provider and model.

With `assistant_prompt_cache` on (the default), the routes that take explicit markers
mark the prefix. The `anthropic` route puts `cache_control` on the system block, which
caches the tools with it, and on the last block of the last message, which caches the
conversation so far for the answer's next turn: two of the provider's four breakpoints,
on one lifetime. The `bedrock` route ends the system block and the last message with a
cache point. The tools carry no marker. The `openai`, `local` and `vertex` routes send
no marker: those providers cache a stable prefix by themselves. The provider ignores a
prefix shorter than its model's minimum, at most 4,096 tokens. At four characters a
token the corpus prefix is about 4,900 tokens and the default one longer, and
`tests/unit/test_assistant_corpus.py` keeps the corpus prefix above that minimum. On
chDB storage ([Loom Lite](loom-lite.md)) a statement cannot run as the analyst user, so
an answer is sent no SQL tool and no SQL instruction, and the corpus prefix is about
4,100 tokens: on a model with that minimum, a corpus answer may read no prefix another
answer wrote, while its later turns still read the conversation its earlier turns
cached. A route whose endpoint refuses the markers, such as a Bedrock model without
prompt caching, fails its answers with `provider_refused` and runs with
`assistant_prompt_cache` false, which sends none.

`assistant_prompt_cache_ttl` is `5m`, the provider's default, sent as no lifetime, or
`1h`: a write then costs twice the input rate against 1.25 times, and each read within
the hour the cached rate. A model that Loom has learned refuses the lifetime is sent
none. The answer loop never re-sends a refused request, so a `1h` that a model refuses
fails its answers with `provider_refused` until the setting goes back to `5m`.

A provider can read a prefix only once the response that wrote it has begun. So within
one process, the first answer on a prefix (`prefix_digest` over the route and model, the
tools and the system text, in `server/assistant/app/prompt_cache.py`) sends at once, and
later answers on it hold their first model call until that answer's response begins, at
most `assistant_prompt_cache_wait_s` (10 seconds by default), inside the answer's
deadline. Each route marks the moment right after its response's status check. A first
answer whose request fails or is cancelled before its response begins releases the
others at once, and the next answer writes; on the offline `fake` route, which sends no
request, the others go when its first turn ends. The host's reads before the first model
call never wait. The gate remembers a prefix for as long as the provider keeps it,
counted from the last answer that used it as the provider counts it: on the `anthropic`
and `bedrock` routes the lifetime their marker asks for, and on a route that sends no
marker five minutes, since `assistant_prompt_cache_ttl` does not reach that provider. It
remembers at most 1,024 prefixes, the least recently used forgotten first;
`process_cache_entries` changes that bound under the name `assistant.prompt_prefixes`.
It holds no state outside the process, and caching off turns it off.

Usage records cache reads and both write lifetimes, priced at their rates. The answer's
ledger row books them per model in `cost_by_model`, as every row that calls a model
does, and carries the answer loop's own totals beside its other facts as
`out_cache_read_tokens` and `out_cache_write_tokens`.
`bench/assistant_cache_replay.py` measures the saving on a deployment, on its owner's
request.

### Reasoning effort

An answer asks for a reasoning effort when its request names one (`effort`: `low`,
`medium` or `high`, in the chat route's `loom` object) or else when
`assistant_reasoning_effort` is set. The setting is a default, not a limit: a request may
ask for more or less. The `anthropic` route sends it as `output_config.effort`, and sends
a `thinking` field only when `assistant_thinking` asks for one ([thinking](#thinking)),
so a model that reasons by default goes on doing so. The `openai` route sends it as
`reasoning.effort`, raised to the lowest effort Loom has learned the model takes. A model
Loom has learned refuses the field is sent none. A 400 that refuses the effort ends its
answer as `provider_refused`, with no request sent again, and Loom learns what it names.
On `openai` the lowest effort a refusal names as supported raises that model's later
answers to it; a refusal that lists none raises nothing, since it does not say which way
the model's range lies. A refusal that names an effort level refuses that value alone, so
a request's effort out of the model's range fails only the answer that asked for it, and
an `assistant_reasoning_effort` out of it fails every answer that takes the default until
it is lowered or unset. Only a refusal of the field itself leaves the effort out of that
model's later answers, the deployment's default included. The other routes (`bedrock`,
`vertex`, `local` and `fake`) send none: a request's effort is not sent there, and while
`assistant_reasoning_effort` is set on one of them the assistant refuses answers with
`effort_unsupported`, which readiness reports, rather than drop the effort from every
answer. The setting is read at start.

Reasoning spends output tokens. Each turn's output cap, `assistant_max_output_tokens`,
bounds its reasoning and its text together, and the answer's token and cost ceilings and
the reservation before each turn count it as output, so an effort raises no bound; with
an effort set, size the cap for the reply and the reasoning expected before it.

The completion's `effort_applied` is true when a model turn was sent with an effort, and
the ledger's `out_effort` names the effort sent, on a failed answer's row too.
`usage.reasoning` and `out_reasoning_tokens` count the reasoning tokens the provider
reports: the `openai` route's `output_tokens_details.reasoning_tokens` and the `vertex`
route's thought tokens. The `anthropic` route counts reasoning inside its output and
reports no figure, so both are null there: unknown, never 0.

### Thinking

`assistant_thinking` (empty by default, live) asks a Claude model for thinking. At
`adaptive`, every model turn of an answer carries `thinking: {"type": "adaptive"}`: in the
request on the `anthropic` route, and in `additionalModelRequestFields` on the `bedrock`
route. Empty sends no `thinking` field. The other routes (`openai`, `vertex`, `local` and
`fake`) send none whatever the setting, and no answer is refused for it. An answer reads
the setting once, so its turns all ask the same and a change applies from the next answer.
No display is asked for, so the provider's default holds, and Loom shows no reasoning.

The setting is for the models listed here. Claude Opus 4.8, 4.7 and 4.6 and Claude
Sonnet 4.6 run without thinking unless the request asks for it, and on Opus 4.8 and 4.7
`{"type": "adaptive"}` is the only way to ask. Models that think by default (Claude Opus 5
and 5.5, Claude Sonnet 5 and 5.5, Claude Haiku 5.5 and the Claude Fable models) take the
field and think as they do without it. Claude 4.5 models (Opus, Sonnet, Haiku) and older
take thinking only with a token budget, which Loom does not send, and do not take
`adaptive`. On the `anthropic` route a 400 whose message has the thinking field as its
subject (it starts with `thinking`, perhaps quoted or after `adaptive`, in any case) ends
its answer as `provider_refused`, and Loom then leaves `thinking` out of that model's
later answers until a restart, as it does a refused effort field. A 400 that only names
thinking later, as one about a replayed block does (`messages.1.content.0: ...`), leaves
thinking on. Such a 400, like a refusal of thinking worded otherwise, goes through the
effort rules: one that names `output_config` or quotes its `effort` key, and quotes no
effort level, is learned as a refusal of the effort, which leaves the effort out of that
model's answers until a restart, even once `assistant_thinking` is cleared. A
refusal of thinking Loom learns nothing from fails every answer to that model until the
setting is cleared, as it does on the `bedrock` route, which learns nothing from a
refusal; on the `anthropic` route its log line says the request asked for thinking,
without its message.
Thinking spends output tokens: `assistant_max_output_tokens` bounds a turn's thinking and
its text together, as it bounds an effort's reasoning, and a turn whose thinking uses up
the cap is cut, which fails the answer as `model_failed`.

A turn that reasons before calling tools returns its thinking and redacted thinking
blocks, with their signatures: content blocks on the `anthropic` route, reasoning content
on the `bedrock` route, which keeps it in the same shape. The host keeps them on the turn
and sends them back unchanged on the next request, each where it stood among the turn's
tool calls, as the provider requires; the `bedrock` route sends them as reasoning content
again. A model that reasons by default returns them with the setting empty too. A tool
turn's text is left out: text beside tool calls fails the answer, so it is whitespace at
most. Reasoning is never streamed, cited, stored, logged or put in a ledger row, never
counts toward the answer's text or `assistant_max_output_chars`, and a turn whose
reasoning passes 1,000,000 characters is refused.

### Provider-side clearing

With `assistant_provider_compaction` on (off by default, live), the `anthropic` route asks
the provider to clear old tool results from its context once a request's input passes an
eighth of `assistant_max_context_bytes` in tokens (12,500 by default), about half the
largest request at four bytes a token: the request carries `context_management` with the
`clear_tool_uses_20250919` edit and that `input_tokens` trigger, under the
`context-management-2025-06-27` beta. The provider's default trigger lies past every
request the default bounds let an answer send. Loom still sends the whole conversation;
the provider replaces the oldest tool results with a placeholder before the model reads
them. Citations still verify, since the check reads Loom's own receipts of what each call
returned, never the provider's context. The provider may count a citation's
`search_result_index` over the search results its clearing left rather than over the
request's, which moves a later result's index down past the cleared ones, where a cleared
read of the same document can stand. A citation of a request sent with the switch on is
therefore matched, among the search results from its index on with the citation's
`source`, to the first whose cited blocks hold its quote, else to the first of them, and
checked against that result as any other.
A [repeat](#repeats) of a call from an earlier turn carries that call's result, which the
model may no longer see. A clear changes the conversation the provider cached after the
prefix, so the turn after it writes that part again and reads less from the cache; the
instructions and tools stay cached. The other routes send neither field, so the setting
changes nothing there.

## Who can use it

Viewer access to the namespace is required. With auth off, the single user asks, and
its answer's token needs a grant in a restricted namespace or a collection. A model-call switch
or an unreadable budget refuses further work. The analysis user remains a separate
read-only database boundary; a model never receives database credentials.

## Rolling upgrades

A build a release behind runs no correction turn and never sends `loom.text_retry`. Its
`assistant.ask` names `citation_retry` and `require_quotes` in `ignored_args`, and its
chat route names `loom.citation_retry` and `loom.require_quotes` there; the Python and
TypeScript SDKs raise `NotAppliedError` when `require_quotes` was sent and the answer
carries a doc, memory or live citation without a quote. It reads a quoted memory or live
marker as no citation, and a quoted doc marker as a citation of a source or section the
answer did not read, marked unverified. Its instructions never teach the quote. A current
chat route sends `loom.text_retry` only to a request that sets `loom.citation_retry`, so
an SDK or a dashboard bundle a release behind, which sets none, reads its stream as it
did.

Migration 442 adds `loom.answer_feedback`; a build N-1 never reads it. Nothing writes the
table until every live replica runs that migration, since an older replica's erasure has
no step for it: until then an answer streams with no record (its completion's
`feedback_recorded` false, counted in `loom.answer.record_failures`) and
`assistant.feedback.submit` answers 503
`rollout_incomplete` with a 30-second retry; `assistant.feedback.close` waits the same way.
A build N-1 answers `assistant.feedback.submit`, `assistant.feedback.list` and
`assistant.feedback.close` as unknown, and names the worklist kind `answer_report` in
`unknown_kinds`; a label on a run it answered is missing, as that run has no record
([rule 882](rolling-upgrades.md#the-rules)). Historical additive migrations and retained
metadata stay readable by an older build. Runtime replacement is a capability cutover,
not proof that old and new assistant implementations can share every deployment setting.
Keep the assistant disabled during a mixed serving fleet until its native path is
verified. Keep mirrored-source creation unavailable until all serving builds and
consumers enforce its publication boundaries. Do not restart a retired runtime to
roll back: its durable queues may execute work. The [cutover procedure](../operations/assistant.md#retention-and-cutover)
requires an approved maintenance window and a separately reviewed rollback plan.

An answer from a build before `searched` and `coverage` carries neither, and the SDKs
read them as empty and null; a ledger row such a build writes lacks the answer's facts
([rule 609](rolling-upgrades.md)). Ask AI then lists no abstention lines, and a document
citation without the display fields reads as its address, linked to the Library, with no
month and year.

A step carries `phase` and `label` where a build before them sent `text`. A dashboard or
SDK reading such a build's steps finds no label and shows no step, so Ask AI's working
line stays "Answering…"; a dashboard or SDK from before labels reading a newer build's
steps finds no `text` and shows none. The answer itself is unaffected, and the server
stores no label.

Prompt caching changes no stored or wire shape. A replica of the build before it sends
its own prefix, with the caller context line in the system block, a roster planned from
the question and no marker, so each build's answers read only that build's prefix from
the provider's cache. That build ignores an override of `assistant_prompt_cache`,
`assistant_prompt_cache_ttl` or `assistant_prompt_cache_wait_s`, and its ledger rows
carry no cache counts. The gate between answers is per process.

Fitted history changes no stored shape ([rule 665](rolling-upgrades.md)). A replica of
the build before it names `history_budget_chars` in `ignored_args` (as
`loom.history_budget_chars` on the chat route), drops `name` and `speaker`, sends the
history as role turns and refuses one over its context bound. A client tells the builds
apart by `history_used`, which only this build sends.

The corpus context changes no stored or wire shape either. A replica of the build before
it answers a corpus question with no catalogue, guide or time line, and ignores an
override of `assistant_catalog_chars` or `assistant_guide_chars`; its prefix differs, so
each build's answers read only that build's prefix from the provider's cache. The kept
catalogues and guides are per process.

A build before turn keys names `turn_key` in `ignored_args` on `assistant.ask`, and
`loom.turn_key` there on the chat route (a build before chat-route options ignores
`loom`), and answers without `turn_key_checked`, so its answers run unchecked and a client
keeps its own dedupe. It neither reads nor writes a marker, and no schema changes: the
marker is a row of the existing idempotency table, and the running answer's lease a key of
the existing lease store. During the roll a repeat that reaches that build runs.

The wrap-up, recoverable results and repeats change no stored shape. A replica of the
build before them ends an answer at its hard budgets and on any refused tool call other
than a reply past its budget or an expired page, which its model reads, refuses a repeat
as `model_failed`, sends no `loom.wrap_up`, `wrapped_up` or `not_checked`, which the SDKs
and Ask AI read as false and empty, and ignores an override of `assistant_wrap_up_share`;
its ledger rows carry none of the wrap-up facts.

Parallel tool calls, reasoning effort and provider-side clearing change no stored shape. A
replica of the build before them sends a turn's calls one at a time, ignores a request's
`effort`, which it names in `ignored_args`, ignores the `assistant_reasoning_effort`
setting, which it does not know, and an override of `assistant_parallel_tool_calls` or
`assistant_provider_compaction`, sends no `effort_applied`, which the SDKs read as false,
and writes no `out_effort` or `out_reasoning_tokens`. Each build sends only its own
requests to the provider, so a reasoning block never crosses builds. Set
`assistant_reasoning_effort` once every replica runs this build: during the roll only
this build sends the effort, and only it refuses answers on a route that takes none
(`effort_unsupported`).

Thinking changes no stored or wire shape. A replica of the build before it ignores
`assistant_thinking` and an override of it, so the answers it serves ask for no thinking,
and its `bedrock` route fails a turn whose model returns reasoning. An answer runs on one
replica, so a reasoning block never crosses builds. Set `assistant_thinking` once every
replica runs this build.

Asking which one changes no stored shape. A replica of the build before it names
`clarify` in `assistant.ask`'s `ignored_args` and ignores `loom.clarify` on the chat
route, and its answer carries no `clarification`, which the SDKs read as none, so the
dashboard shows it as any answer. Answering is a safe reading of the option, so no client
raises `NotAppliedError` for it. A dashboard bundle a release behind sends no `clarify`.

Charts change no stored shape. A replica of the build before them offers no chart tool,
sends no `loom.chart`, `charts` or `charts_dropped`, which the SDKs read as empty, and
writes no chart facts; on `assistant.ask` it names `charts` in `ignored_args`, and on the
chat route `loom.charts`. An SDK from before charts skips `loom.chart` as any `loom.*`
event it does not know. An answer runs on one replica, so its declarations only name the
results it read there.

The online answer judge writes under the same gate as the record: no judge row until
every live replica runs migration 442. A build without the judge grades nothing and reads
a judge row as the online judge's label of the run, which the table held from its first
version. Each replica samples, checks and books its own answers, and the spend check
reads the judge's booked spend across the deployment.

From version 11 on, the settings of each statement that writes the analyst's main profile
start with `INHERIT` of the operator's profile. A build at version 10 never writes over it,
so during the roll the inherited profile stays in force, and that build's `insights.query`
statements run on the serving compute until it is replaced, since it does not read
`LOOM_CH_ANALYST_HOST`.

## Source entry points

- `server/assistant/app/runtime.py`: admission, mirror marking and publication.
- `server/assistant/app/answer_set.py`: the namespaces an answer reads.
- `server/assistant/app/agent.py`: bounded host and model orchestration.
- `server/assistant/app/tools.py`: registry schemas and authenticated MCP dispatch.
- `server/assistant/app/evidence.py`: citation receipts and quotes.
- `server/assistant/app/charts.py`, `clarify.py`: the chart and clarification
  declarations the host runs itself.
- `server/assistant/domain/corrections.py`: citation failure reasons and the correction
  message.
- `server/assistant/domain/searched.py`, `app/ledger_facts.py`: what an answer
  searched, its coverage and its ledger facts.
- `server/assistant/app/answer_record.py`, `feedback.py`: an answer's record and its
  labels.
- `server/assistant/app/answer_judge.py`: the online answer judge's definition, its
  grading path and its queue.
- `server/assistant/app/search_results.py`: document reads as provider search results.
- `server/assistant/domain/timings.py`: a tool result without the time its read took.
- `server/assistant/app/prompt_cache.py`: the cached prefix's digest and the gate that
  lets one answer write it.
- `server/assistant/app/catalogue.py`, `server/assistant/domain/corpus_context.py`: the
  catalogue and guide reads a process keeps, and the corpus context they render.
- `server/llm/agent.py`, `agent_http.py`, `agent_bedrock.py`, `agent_vertex.py`:
  streaming model protocol.
- `server/assistant/app/routes.py`, `ask.py`: chat and op surfaces.

## Invariants

Each tool authorizes the asker's subject and fixed scope. A result cannot grant access.
Each answer has one run, finite work and one model usage capture per sent turn. Required
private delivery and source checks precede completion. The one background model job is
the sampled online answer judge, whose queue lives in process memory, holds no answer
past shutdown and is never resumed. No operator data is deleted as part of runtime
replacement.

## Related

- [Answer sets](answer-sets.md)
- [Storage authority](storage-authority.md)
- [Rolling upgrades](rolling-upgrades.md)
- [LLM architecture](llm-architecture.md)
- [Assistant setup](../operations/assistant.md)
