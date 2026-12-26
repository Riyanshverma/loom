"""One turn's pass: the admission pass checks it, the answering pass asks Loom and posts.

A turn picked again after a lost lease, a drain or `chat-app replay` first looks for the
answer an earlier attempt posted, and settles from it instead of asking again. Both
passes then run the turn's checks (`Runner._checks`): the conversation, the person, the
replica's readiness, the question, the conversation's audience and where its answer
goes and, for a mapped person, Loom's confirmation that it acts for them. A refused turn
gets the app's own sentence, and no answer is asked for. A replica that is not ready
refuses every turn with the unavailable note before it reads the question, a read that
needs the platform's history scopes in a channel, and so before its first Loom call; in
the admission pass, which has not yet resolved where the answer goes, only the asker sees
it outside a direct conversation. The checks read through caches, so the answering pass
repeats them without new calls, and refuses with the same sentence when a fact changed
between the passes. Only the admission pass counts the question against its person's
limit, in every attempt: the count leaves the turn's own row out, so a turn whose
earlier pass ended before or after the count is counted once.

A direct message that is one of the command words alone (`commands`) passes the same
checks, then gets the app's own reply as its answer and settles `command`, with no model
call: in the admission pass, unless it waits behind the asker's earlier turn in the
thread, and then in the answering pass.

The admission pass records where the answer goes (`audience.resolve`): the question's
thread, or the asker's direct conversation with the app when not everyone in the
conversation may read it. Under the second, every post of the turn goes there, and the
conversation gets only a pointer the asker alone sees.

The answering pass reads the thread the question replies in: past
`threads.dm_message_cap` human messages in a direct conversation it posts the cap note
and asks nothing, and otherwise it sends the thread's newest messages as the question's
history (`threads.history`). It asks Loom under the turn's request id and audience, and
posts nothing until the answer is whole: its citations checked, its completion read, and
its echo showing it was read for that audience within the answer set. The answer is
composed and split into at most four messages (`renderer.compose`, `renderer.split`),
which `Runner.post_parts` posts in order, each marked with its place in the set, the
last ending with the answer's buttons (`feedback.actions_for`), then its charts
(`charts.post_charts`); an answer with nothing to show is never posted. Every other post
goes through `Runner.post`. Both fence the lease before each post, so a replica whose
lease another one took posts nothing more, and both post only entries of the message
inventory. Just before an answer goes to a conversation's thread, the conversation is
read again past every cache, its members and membership check included: when it would no
longer take, in the thread, an answer read for the answer's audience (`audience.covers`),
or cannot be read, the answer goes to the asker alone instead. A resumed turn that finds
only some of its answer's messages, or a refusal the platform would repeat after some of
them posted, posts the lost-answer note in place of the rest.
"""

from __future__ import annotations

import asyncio
import dataclasses
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from loom_chat_app import (
    admission,
    alerts,
    audience,
    charts,
    commands,
    feedback,
    identity,
    inventory,
    limits,
    logs,
    metrics,
    sources,
    threads,
)
from loom_chat_app.adapters.base import (
    POST_TYPE,
    Adapter,
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    MessageRef,
    Part,
    PlatformError,
    Posted,
    Target,
    ThreadMessage,
)
from loom_chat_app.admission import ConversationFacts, Refused
from loom_chat_app.audience import Resolution
from loom_chat_app.catalog import Catalog, Reader
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.home import Home
from loom_chat_app.loom_client import (
    AnswerResult,
    Asker,
    AskRequest,
    LoomClient,
    LoomFailure,
    Requeue,
    Retry,
    Step,
    bounded,
    classify,
)
from loom_chat_app.loom_client import Final as FinalAnswer
from loom_chat_app.progress import (
    END_MARK,
    QUEUED,
    STREAM_CLOSE_WAIT_S,
    EndMark,
    Progress,
    Run,
    StopSource,
    Waiting,
    label_of,
)
from loom_chat_app.readiness import State as ReadinessState
from loom_chat_app.renderer import compose, ir
from loom_chat_app.store.base import (
    REPLAYED,
    Delivery,
    Store,
    StoreUnavailable,
    Turn,
    posted_item,
    posted_items,
)

# The reason a drain hands a turn back with. Its attempt is not counted, but it may have
# posted the answer before the drain cancelled it.
DRAINED = "drained"
# The reasons a picked turn looks for its answer post with, whatever its attempts: a
# drain does not count its attempt, and `chat-app replay` resets them.
_RESUMED_REASONS = frozenset({DRAINED, REPLAYED})
_TOO_LONG: Final = Refused("question_too_long", "too_long", "question_too_long")
# A question with no text once the app's own mention is removed: Loom is asked nothing.
_EMPTY: Final = Refused("question_empty", "refused", "question_empty")
# The outcomes `_refuse` counts in `refusals`: a turn refused for its conversation, its
# person or its question. The limits count their own refusals.
_REFUSALS: Final = frozenset({"refused", "too_long"})
# The event kinds that come only from a direct conversation of the asker and the app.
_DIRECT_EVENTS: Final = frozenset({"direct", "edit"})
# The longest the owner line's read may hold an answer back.
OWNER_LINE_S: Final = 2.0


@dataclass(frozen=True)
class TurnContext:
    """What a turn's checks found, in memory only: each pass builds it again."""

    kind: ConversationKind
    asker: Asker
    question: ThreadMessage  # the question as it reads now
    resolution: Resolution  # the audience the answer is read for, and where it goes


class LeaseLost(Exception):
    """The fence found another replica's live lease on the turn."""


class AnswerLost(Exception):
    """The platform refused a message of an answer after an earlier one posted: the
    lost-answer note took the place of the rest, and the turn settled."""


class Runner:
    """Runs the turns the scheduler leased, one call per turn and pass."""

    def __init__(
        self,
        cfg: ChatAppConfig,
        store: Store,
        adapter: Adapter,
        loom: LoomClient,
        readiness: Callable[[], ReadinessState],
        *,
        holder: str,
        directory: audience.Directory | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.adapter = adapter
        self.loom = loom
        self.readiness = readiness  # the replica's readiness now (`Readiness.current`)
        self.holder = holder
        # What the late-reply line measures an answer's delay by, and the sources list a
        # channel's wait; `monotonic` ends a kept catalogue view, which a step of the wall
        # clock must not do.
        self.clock = clock
        # The scheduler takes one before it leases a turn for its answering pass.
        self.slots = limits.Slots(cfg.limits.inflight_per_replica)
        self.conversations = admission.ConversationCache()
        self.grants = identity.GrantCache()
        self.directory = directory or audience.Directory(adapter, cfg.audience)
        self.membership = audience.MembershipCheck(adapter, self.directory, loom, cfg.audience)
        self.progress = Progress(self)
        self.catalog = Catalog(cfg, loom, self.directory, clock=clock, monotonic=monotonic)
        self.home = Home(cfg, adapter, loom, readiness, self.catalog, self.grants)

    def answer_target(self, turn: Turn) -> Target:
        """Where the turn's answer goes, and so where a resumed turn looks for it: the
        question's thread, which a question at the top of a conversation starts; under
        `asker` delivery, which the admission pass records before any Loom call, the
        asker's direct conversation with the app."""
        if turn.delivery == "asker":
            if turn.dm_conversation:
                return Target(turn.dm_conversation, "")
            return Target.dm(turn.requester)
        return _thread(turn)

    async def run_turn(self, turn: Turn) -> None:
        # A Stop that reaches this replica during the pass finds the pass's run, and the
        # poll does for one that reached another replica.
        self.progress.runs[turn.turn_id] = Run()
        try:
            # One request id for every Loom call, note and settle of the turn, kept
            # across attempts. Set here, so the handlers below settle under it too.
            if not turn.request_id:
                rid = await self.store.set_request_id(turn.turn_id, "chat-" + secrets.token_hex(12))
                turn = dataclasses.replace(turn, request_id=rid)
            await self._attempt(turn)
        except LeaseLost:
            metrics.TURNS.add(1, {"event": "lease_lost"})  # another replica holds it
        except PlatformError as e:
            if e.retryable:
                await self._requeue(turn, "stored", counted=True, reason=e.code)
            else:
                await self.finish(turn, "failed", "error", e.code)
        except StoreUnavailable as e:
            # The lease lapses and the reaper returns the turn.
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
        except asyncio.CancelledError:
            # A drain: back to the pass it was picked for, the attempt not counted.
            await asyncio.shield(
                self._requeue(
                    turn,
                    "admitted" if turn.was == "admitted" else "stored",
                    counted=False,
                    reason=DRAINED,
                    delay_s=0,
                )
            )
            raise
        except Exception as e:  # noqa: BLE001 — one turn's failure must not stop the scheduler
            logs.error("turn_error", turn_id=turn.turn_id, error=type(e).__name__)
            await self._requeue(turn, "stored", counted=True, reason="internal")
        finally:
            self.progress.end(turn.turn_id)

    async def _attempt(self, turn: Turn) -> None:
        # One conversation lookup per pass, for the resume check and the checks alike: a
        # failed one is never cached, so a second would ask the platform again.
        ref = ConversationRef(turn.workspace, turn.conversation)
        info = await admission.lookup(self.adapter, ref, cache=self.conversations)
        # An earlier attempt may have posted the answer: settle from it, in either pass,
        # before any other check or note.
        resumed = turn.attempts > 1 or turn.reason in _RESUMED_REASONS
        if resumed and await self._resume(turn, look=_may_read_target(turn, info)):
            return
        if turn.stop_requested_at is not None:
            # Stopped while it waited, or while the replica running it was lost: it ends
            # before its checks, with no Loom call. The row holds where it is answered.
            await self._end_stopped(turn, "remote")
            return
        ctx = await self._checks(turn, info)
        if ctx is None:
            return
        turn = dataclasses.replace(turn, delivery=ctx.resolution.delivery)
        if turn.was == "stored":
            # The admission pass: no slot and no order rule; it never asks for an answer.
            # The asker sees the first signals before the turn waits for anything: a
            # question behind their earlier one in the thread gets the queued note. A
            # command needs no slot: it is answered now, unless it waits behind the
            # asker's earlier turn, as a question would.
            waiting = await self._waiting(turn)
            if waiting != "own_turn" and (cmd := self._command_of(ctx)):
                await self._command(turn, ctx, cmd)
                return
            if waiting == "own_turn":
                await self._queued_note(turn)
            title = threads.session_title(ctx.question.text)
            await self.progress.begin(turn, ctx, title=title, waiting=waiting)
            if await self._stopped(turn):
                return
            if not await self.store.mark_admitted(turn.turn_id, self.holder):
                metrics.TURNS.add(1, {"event": "lease_lost"})
            return
        await self._answer(turn, ctx)

    def _command_of(self, ctx: TurnContext) -> commands.CommandName | None:
        """The command the question is, as it reads now; only in a direct conversation of
        the asker and the app, so a mention in a channel is a question."""
        if ctx.kind != "direct":
            return None
        return commands.match(ctx.question.text, self.cfg.ui.commands)

    async def _command(self, turn: Turn, ctx: TurnContext, cmd: commands.CommandName) -> None:
        """Answer the command with the app's own reply, where the answer goes, and settle
        the turn `command` with the command as its reason: no model is asked. An asker
        Loom refuses to act for is refused as a question of theirs is."""
        reply = await commands.run(
            cmd,
            Reader(turn.workspace, turn.requester, ctx.asker),
            cfg=self.cfg,
            catalog=self.catalog,
            state=self.readiness(),
            loom=self.loom,
            request_id=turn.request_id,
        )
        if isinstance(reply, Refused):
            await self._refuse(turn, reply, ctx.kind)
            return
        entry, vars = reply
        target = self.answer_target(turn)
        await self.post(turn, target, entry, vars, part="answer", kind=ctx.kind)
        await self.finish(turn, "posted", "command", cmd)

    async def _waiting(self, turn: Turn) -> Waiting:
        """What the admitted turn waits for: the asker's earlier open turn in the thread,
        a slot of this replica, or nothing."""
        if await self.store.earlier_open(turn):
            return "own_turn"
        return "slot" if self.slots.full else "no"

    async def _queued_note(self, turn: Turn) -> None:
        """Tell the asker the question is answered after their earlier one, where it was
        asked: in the thread, or under `asker` delivery to them alone. A signal: the turn
        goes on without it."""
        place: ir.Place | None = "private" if turn.delivery == "asker" else None
        try:
            await self.post(turn, _thread(turn), "queued_note", {}, part="note", place=place)
        except PlatformError as e:
            logs.warning("queued_note_failed", turn_id=turn.turn_id, error=e.code)
            return
        metrics.QUEUED_NOTES.add(1)

    async def _checks(self, turn: Turn, info: ConversationInfo | None) -> TurnContext | None:
        """The turn's checks, in order, before any answer is asked for, starting from the
        pass's conversation lookup (`info`, None when it failed); None once a check
        refused or skipped the turn and settled it. A mapped private conversation's
        membership check and the confirmation `/v1/whoami` are the only Loom calls among
        them, and run on a replica that is ready, after every platform check."""
        facts = admission.admit(info)
        if isinstance(facts, Refused):
            await self._refuse(turn, facts, info.kind if info is not None else None)
            return None
        person = await self.adapter.person(turn.requester)
        decision = identity.decide(person, self.cfg.identity)
        if isinstance(decision, identity.Skip):
            await self.finish(turn, "failed", "skipped", decision.reason)
            return None
        if isinstance(decision, Refused):
            await self._refuse(turn, decision, facts.kind)
            return None
        state = self.readiness()  # one reading for the readiness and the audience checks
        # Before the question's read, which fails in a channel while the app lacks a
        # history scope the readiness check names, so the asker still gets the note.
        if not await self._ready(turn, facts.kind, state):
            return None
        asked = await self.adapter.message(MessageRef(turn.conversation, turn.message_key))
        if asked is None:  # deleted: the store never holds the question, and nothing is posted
            await self.finish(turn, "failed", "skipped", "question_gone")
            return None
        if not asked.text.strip():
            await self._refuse(turn, _EMPTY, facts.kind)
            return None
        if len(asked.text) > limits.MAX_MESSAGE_CHARS:
            await self._refuse(turn, _TOO_LONG, facts.kind)
            return None
        # Counted in every admission pass: an earlier pass may have ended before its count.
        if turn.was == "stored" and not await self._within_limit(turn, facts.kind):
            return None
        resolved = await self._resolve(turn, facts, state)
        if isinstance(resolved, Refused):
            await self._refuse(turn, resolved, facts.kind)
            return None
        res, kind = resolved
        if res.delivery == "asker" and isinstance(decision, identity.Automation):
            # A bot cannot be sent a direct message, and not everyone here may read it.
            await self.finish(turn, "failed", "skipped", "automation_restricted")
            return None
        if res.delivery != turn.delivery:
            if turn.was != "stored":
                # A fact changed since the admission pass recorded where the answer goes:
                # the turn ends there, and no answer goes elsewhere.
                vars = {"request_id": turn.request_id}
                await self._note(turn, "unavailable", vars, kind=kind)
                await self.finish(turn, "failed", "error", "audience_changed")
                return None
            await self.record_delivery(turn, res.delivery)
            turn = dataclasses.replace(turn, delivery=res.delivery)
        if isinstance(decision, identity.Mapped):
            confirmed = await identity.confirm_grant(
                decision,
                self.loom,
                self.grants,
                request_id=turn.request_id,
                required=self.cfg.identity.required_grant,
            )
            if isinstance(confirmed, Retry):
                await self._retry(turn, confirmed)
                return None
            if isinstance(confirmed, Refused):
                if confirmed.entry == "unavailable":  # the app's side, never the person's
                    logs.error(
                        "grant_check_failed",
                        turn_id=turn.turn_id,
                        request_id=turn.request_id,
                        reason=confirmed.reason,
                    )
                await self._refuse(turn, confirmed, kind)
                return None
        return TurnContext(kind, identity.asker(decision), asked, res)

    async def _resolve(
        self, turn: Turn, facts: ConversationFacts, state: ReadinessState, *, fresh: bool = False
    ) -> tuple[Resolution, ConversationKind] | Refused:
        """The conversation's audience and where its answer goes (`audience.resolve`),
        with the conversation's kind as the membership check last read it; the refusal
        when its members cannot be read, by the membership check or after it, or are read
        with no reader among them. Its members are read only when the rules need them
        (`audience.reads_members`); a mapped private conversation's membership check reads
        them first, afresh, and the read for its guests finds them kept. `fresh`: `facts`
        were read from the platform just now, and the membership check, which takes their
        kind, or the members where no check read them, are read now, whatever is kept."""
        member = None
        if audience.reads_members(facts.kind, turn.conversation, self.cfg.audience):
            ref = ConversationRef(turn.workspace, turn.conversation)
            group = self.cfg.audience.map.get(turn.conversation)
            if group and facts.kind == "private":
                member = await self.membership.check(
                    ref, group, request_id=turn.request_id, kind=facts.kind if fresh else None
                )
                if member.reason == "platform_failed":
                    # Nothing of the members was kept, so a read of them would ask again.
                    return admission.LOOKUP_FAILED
                if member.reason == "became_public":
                    facts = dataclasses.replace(facts, kind="public")
            # A check reads the members afresh, unless it found the conversation public.
            read = member is not None and member.reason != "became_public"
            try:
                members = await self.directory.members(ref, fresh=fresh and not read)
            except PlatformError as e:
                logs.warning("members_lookup_failed", turn_id=turn.turn_id, error=e.code)
                return admission.LOOKUP_FAILED
            people = audience.readers(members)
            if not people:
                # The asker is one, so a list with no reader is no answer, as the
                # membership check reads it: a guest left out of it would read the answer.
                error = audience.NO_READERS
                logs.warning("members_lookup_failed", turn_id=turn.turn_id, error=error)
                return admission.LOOKUP_FAILED
            facts = dataclasses.replace(facts, has_guests=any(p.is_guest for p in people))
        res = audience.resolve(
            facts, turn.conversation, cfg=self.cfg.audience, member=member, groups=state.groups
        )
        return res, facts.kind

    async def _ready(self, turn: Turn, kind: ConversationKind, state: ReadinessState) -> bool:
        """Whether the replica is ready (`state`). A replica that is not refuses the turn
        with the unavailable note, settling it with the first failing check as the reason,
        so no question is asked while Loom's trust, its acting-for or the app's token is
        broken. The admission pass has not resolved where the answer goes, so outside a
        direct conversation only the asker sees its note."""
        failures = state.failures
        if not failures:
            return True
        unavailable = Refused("unavailable", "error", failures[0].name)
        place: ir.Place | None = "private" if turn.was == "stored" and kind != "direct" else None
        await self._refuse(turn, unavailable, kind, place=place)
        logs.error(
            "not_ready_refusal",
            turn_id=turn.turn_id,
            request_id=turn.request_id,
            checks=[f.name for f in failures],
        )
        return False

    async def _within_limit(self, turn: Turn, kind: ConversationKind) -> bool:
        """Whether the question is within its person's limit. Past it, the first question
        in the window gets the notice and the limited mark, a later one only the mark,
        and the turn settles `rate_limited`: it is never answered later, so a failed note
        or mark still refuses it."""
        per_person = self.cfg.limits.per_person
        verdict = await self.store.per_person(
            turn, questions=per_person.questions, window_s=per_person.window_s
        )
        if verdict == "ok":
            return True
        try:
            if verdict == "notice":
                vars = {
                    "questions": str(per_person.questions),
                    "window_s": str(per_person.window_s),
                }
                await self._note(turn, "per_person_notice", vars, kind=kind)
            ref = MessageRef(turn.conversation, turn.message_key)
            await self.adapter.mark(ref, self.cfg.ui.marks.limited)
        except PlatformError as e:
            logs.warning("limit_signal_failed", turn_id=turn.turn_id, error=e.code)
        reason = "limited_notice" if verdict == "notice" else "per_person"
        if await self.finish(turn, "failed", "rate_limited", reason):
            metrics.REFUSALS.add(1, {"reason": reason})
        return False

    async def _refuse(
        self,
        turn: Turn,
        refused: Refused,
        kind: ConversationKind | None,
        *,
        place: ir.Place | None = None,
    ) -> None:
        """Post the refusal's entry, for `place` when given, and settle the turn with its
        outcome and reason."""
        vars = self._vars(refused.entry, turn)
        await self._note(turn, refused.entry, vars, kind=kind, place=place)
        if await self.finish(turn, "failed", refused.outcome, refused.reason):
            if refused.outcome in _REFUSALS:
                metrics.REFUSALS.add(1, {"reason": refused.reason})

    def _vars(self, entry: str, turn: Turn) -> dict[str, str]:
        """The vars a note's entry fills, of those every note may name."""
        return inventory.note_vars(entry, self.cfg.ui.help_pointer, turn.request_id)

    async def expire(self, turn: Turn) -> None:
        """Refuse a turn whose wait for a slot ran out, leased by `expire_queued`: the
        asker reads `busy`, and the turn is never answered late. One its asker stopped
        while it waited ends stopped instead, as when it is picked."""
        try:
            if turn.stop_requested_at is not None:
                await self._end_stopped(turn, "remote")
            else:
                await self._busy(turn, self._known_kind(turn))
        except LeaseLost:
            metrics.TURNS.add(1, {"event": "lease_lost"})

    async def _busy(self, turn: Turn, kind: ConversationKind | None) -> None:
        try:
            await self._note(turn, "busy", self._vars("busy", turn), kind=kind)
        except PlatformError as e:
            logs.warning("limit_signal_failed", turn_id=turn.turn_id, error=e.code)
        if await self.finish(turn, "failed", "rate_limited", "queue_wait"):
            metrics.REFUSALS.add(1, {"reason": "queue_wait"})

    def _known_kind(self, turn: Turn) -> ConversationKind | None:
        """The conversation's kind as admission last read it, if it still holds it."""
        info = self.conversations.get(ConversationRef(turn.workspace, turn.conversation))
        return info.kind if info is not None else None

    async def _answer(self, turn: Turn, ctx: TurnContext) -> None:
        """The answering pass, under a slot, after the requester's earlier turns in the
        thread ended."""
        if cmd := self._command_of(ctx):
            await self._command(turn, ctx, cmd)
            return
        await self.progress.begin(turn, ctx, title=threads.session_title(ctx.question.text))
        keep = self.cfg.threads.history_messages
        thread = await threads.replies(self.adapter, turn, ctx.question, keep=keep)
        if threads.dm_capped(ctx.kind, ctx.question, thread, self.cfg.threads.dm_message_cap):
            await self._note(turn, "dm_cap", {}, kind=ctx.kind)
            if await self.finish(turn, "posted", "dm_cap", ""):
                metrics.DM_CAP.add(1)
            return
        origin = None
        if ctx.kind == "direct" and thread:
            origin = await self.store.turn_by_dm(
                turn.platform, turn.workspace, turn.conversation, turn.thread_key
            )
        history = await threads.history(
            self.adapter,
            turn,
            ctx.question,
            thread,
            origin=origin,
            limit=keep,
        )
        res = ctx.resolution
        options: dict[str, Any] = {}
        if self.cfg.loom.namespaces:
            options["namespaces"] = list(self.cfg.loom.namespaces)
        if res.audience is not None:
            options["audience"] = res.audience
        question = ctx.question.text
        req = AskRequest(question, history, turn.turn_id, turn.request_id, ctx.asker, options)
        try:
            answer = await self._unless_stopped(turn, req)
        except LoomFailure as f:
            await self._failed(turn, f, ctx.kind)
            return
        if not isinstance(answer, AnswerResult):
            await self._end_stopped(turn, answer)
            return
        if (used := answer.history_used) is not None:
            logs.info(
                "history_used",
                turn_id=turn.turn_id,
                request_id=turn.request_id,
                read=used.read,
                left_out=used.left_out,
                cut=used.cut,
            )
        if entry := audience.screen_withheld_entry(answer):
            # Nothing is posted for the conversation's audience: the asker alone is told.
            await self._note(turn, entry, {}, kind=ctx.kind, run_id=answer.run_id)
            outcome = answer.outcome or "no_answer"
            await self.finish(turn, "failed", outcome, "screen_withheld", run_id=answer.run_id)
            return
        if not audience.echo_ok(answer, res, self.cfg.loom):
            vars = {"request_id": turn.request_id}
            await self._note(turn, "unavailable", vars, kind=ctx.kind, run_id=answer.run_id)
            if await self.finish(turn, "failed", "error", "audience_echo", run_id=answer.run_id):
                metrics.AUDIENCE_MISMATCH.add(1)
            return
        # A direct conversation is the asker's and the app's alone, whatever becomes of it.
        moved = (
            turn.delivery == "thread"
            and res.rule != "direct"
            and not await self._destination_holds(turn, answer)
        )
        if moved:
            if ctx.asker.kind == "automation":
                # A bot cannot be sent a direct message, and the conversation no longer
                # takes the answer.
                if await self.finish(
                    turn, "failed", "skipped", "automation_restricted", run_id=answer.run_id
                ):
                    metrics.DESTINATION_CHANGED.add(1)
                return
            await self.record_delivery(turn, "asker")
            turn = dataclasses.replace(turn, delivery="asker")
        parts, vars = await self._compose(turn, ctx, answer)
        if not parts:
            # Nothing to show, such as an answer of only markers Loom could not verify.
            vars = {"request_id": turn.request_id}
            await self._note(turn, "empty_answer", vars, kind=ctx.kind, run_id=answer.run_id)
            await self.finish(turn, "failed", "error", "empty_answer", run_id=answer.run_id)
            return
        withheld = audience.withheld_note_due(answer, res)
        try:
            if turn.delivery == "asker":
                noted, target = await self._deliver(
                    turn, parts, vars, answer=answer, withheld=withheld, kind=ctx.kind
                )
            else:
                target = self.answer_target(turn)
                await self.post_parts(
                    turn, target, "answer", parts, vars, run_id=answer.run_id, kind=ctx.kind
                )
                noted = withheld and await self._withheld_note(turn, target, kind=ctx.kind)
        except AnswerLost:
            return
        if answer.charts:
            # The answer shows, so its signals clear before its charts are drawn and
            # posted, under the lease; the turn settles once they are.
            await self._settle(turn, END_MARK["posted"], keep_run=True)
            await charts.post_charts(self, turn, answer, target, enabled=self.cfg.charts.enabled)
        reason = "destination_changed" if moved else ""
        if await self.finish(turn, "posted", answer.outcome or "ok", reason, run_id=answer.run_id):
            if res.fallback:
                metrics.AUDIENCE_MAP_FALLBACK.add(1)
            if noted:
                metrics.WITHHELD_NOTES.add(1)
            if moved:
                metrics.DESTINATION_CHANGED.add(1)
        # An answer got through: the next misconfiguration alerts the owner again.
        await alerts.release(self.store, "loom_misconfigured")

    async def _compose(
        self, turn: Turn, ctx: TurnContext, answer: AnswerResult
    ) -> tuple[list[tuple[ir.Block, ...]], dict[str, str]]:
        """The answer's messages, none when it has nothing to show, and the vars each
        records: the answer's text as it was parsed. For an answer that found nothing, the
        owner line is read acting for the asker, or as the app for an automation, within
        `OWNER_LINE_S`; an unmapped person's answer reads none."""
        ui, home = self.cfg.ui, self.cfg.loom.namespace
        show = ui.show_statements
        text, numbered = await compose.answer_text(self.adapter, answer, show_statements=show)
        if not (blocks := compose.parse(answer, text, ui)):
            return [], {}
        owner = None
        asker = ctx.asker
        if ui.owner_line and answer.support == "none" and asker.kind != "unmapped":
            owner = await sources.owner_line(
                self.loom,
                asker.subject if asker.kind == "person" else None,
                numbered,
                org=self.cfg.loom.org,
                home=home,
                request_id=turn.request_id,
                timeout_s=OWNER_LINE_S,
            )
        parts, cut = compose.answer_parts(
            answer,
            blocks,
            numbered,
            self.adapter.limits,
            ui=ui,
            home=home,
            header=await self._header(turn, ctx),
            owner=owner,
            files=ctx.question.files,
            trailer=charts.dropped_lines(answer),
            actions=feedback.actions_for(turn, answer, feedback=self.cfg.feedback.enabled),
        )
        if cut:
            metrics.RENDERER_OMISSIONS.add(1, {"kind": "answer_cut"})
        return parts, {"answer": text}

    async def _header(self, turn: Turn, ctx: TurnContext) -> tuple[ir.Block, ...]:
        """What the answer starts with: under `asker` delivery the question it answers
        and a link to it, then the late-reply line when it comes late. Built once Loom
        answered, so a failed read leaves its lines out rather than fail the answer."""
        header: tuple[ir.Block, ...] = ()
        if turn.delivery == "asker":
            asked = MessageRef(turn.conversation, turn.message_key)
            try:
                link = await self.adapter.permalink(asked, threads.reply_thread(turn))
            except PlatformError as e:
                logs.warning("permalink_failed", turn_id=turn.turn_id, error=e.code)
            else:
                header = threads.delivery_header(ctx.question.text, link)
        late = await threads.late_line(
            self.adapter, turn, now=self.clock(), after_s=self.cfg.ui.late_reply_after_s
        )
        return header + late

    async def _deliver(
        self,
        turn: Turn,
        parts: Sequence[tuple[ir.Block, ...]],
        vars: Mapping[str, str],
        *,
        answer: AnswerResult,
        withheld: bool,
        kind: ConversationKind,
    ) -> tuple[bool, Target]:
        """The answer in the asker's direct conversation, each message recorded where it
        landed as it lands, so a resumed turn finds the conversation and a follow-up under
        the last message finds the turn; the note beside it when due, and the pointer only
        the asker sees in the conversation. Whether the note was posted, and where the
        answer's charts follow it: the top of the conversation it landed in."""
        dm, place = self.answer_target(turn), audience.answer_place(turn.delivery)

        async def landed(post: Posted) -> None:
            await self.record_delivery(
                turn, "asker", dm_conversation=post.conversation, dm_message_key=post.key
            )

        posted = await self.post_parts(
            turn,
            dm,
            "answer",
            parts,
            vars,
            run_id=answer.run_id,
            kind=kind,
            place=place,
            landed=landed,
        )
        last = posted[-1]
        noted = False
        if withheld:
            beside = Target(last.conversation, last.key)
            noted = await self._withheld_note(turn, beside, place=place)
        await self._pointer(turn, kind)
        return noted, Target(last.conversation, "")

    async def _withheld_note(
        self,
        turn: Turn,
        target: Target,
        *,
        kind: ConversationKind | None = None,
        place: ir.Place | None = None,
    ) -> bool:
        """Tell the asker beside their answer that the audience left out sources they may
        read (`_aside`); whether it was posted."""
        return await self._aside(
            turn,
            target,
            "withheld_for_audience",
            "note",
            log_event="withheld_note_failed",
            kind=kind,
            place=place,
        )

    async def record_delivery(
        self, turn: Turn, delivery: Delivery, *, dm_conversation: str = "", dm_message_key: str = ""
    ) -> None:
        """Record where the turn's answer goes, under the turn's lease."""
        recorded = await self.store.set_delivery(
            turn.turn_id,
            self.holder,
            delivery,
            dm_conversation=dm_conversation,
            dm_message_key=dm_message_key,
        )
        if not recorded:
            raise LeaseLost(turn.turn_id)

    async def _destination_holds(self, turn: Turn, answer: AnswerResult) -> bool:
        """Whether the question's conversation, read again past every cache just before
        the answer is posted in it, still takes its answers in the thread under an audience
        the answer's echoed audience covers (`audience.covers`): the conversation is read
        once, and its members and a mapped one's membership check, which takes the
        conversation's kind from that read, are read now. A lookup that fails, or a
        conversation admission now refuses, does not hold."""
        ref = ConversationRef(turn.workspace, turn.conversation)
        info = await admission.lookup(self.adapter, ref, cache=self.conversations, fresh=True)
        facts = admission.admit(info)
        if isinstance(facts, Refused):
            return False
        resolved = await self._resolve(turn, facts, self.readiness(), fresh=True)
        if isinstance(resolved, Refused):
            return False
        now, _ = resolved
        return now.delivery == "thread" and audience.covers(answer.audience or None, now.audience)

    async def _note(
        self,
        turn: Turn,
        entry: str,
        vars: Mapping[str, str],
        *,
        kind: ConversationKind | None,
        run_id: str = "",
        place: ir.Place | None = None,
    ) -> None:
        """A note to the asker in place of the answer: where the answer goes, for `place`
        when given, and under `asker` delivery with the pointer the asker alone sees in
        the conversation."""
        target = self.answer_target(turn)
        place = audience.answer_place(turn.delivery) or place
        await self.post(
            turn, target, entry, vars, part="note", run_id=run_id, kind=kind, place=place
        )
        if turn.delivery == "asker":
            await self._pointer(turn, kind)

    async def _pointer(self, turn: Turn, kind: ConversationKind | None) -> None:
        """Point the asker alone at what was posted in their direct conversation
        (`_aside`)."""
        target = _thread(turn)
        await self._aside(
            turn, target, "delivered_pointer", "pointer", log_event="pointer_failed", kind=kind
        )

    async def _aside(
        self,
        turn: Turn,
        target: Target,
        entry: str,
        part: Part,
        *,
        log_event: str,
        kind: ConversationKind | None = None,
        place: ir.Place | None = None,
    ) -> bool:
        """A post that follows the one the asker reads, the answer or a note: the
        platform refusing it, as when the asker left the conversation meanwhile, is
        logged as `log_event`, and the turn settles from what was posted; whether it was
        posted."""
        try:
            await self.post(turn, target, entry, {}, part=part, kind=kind, place=place)
        except PlatformError as e:
            logs.warning(log_event, turn_id=turn.turn_id, error=e.code)
            return False
        return True

    async def _unless_stopped(self, turn: Turn, req: AskRequest) -> AnswerResult | StopSource:
        """Loom's answer, or who stopped it first. The stream runs as a task of its own
        beside the turn's Stop: a Stop cancels it, which closes the response, so Loom
        stops the answer and records it as cancelled. A Stop during the pass's checks
        asks Loom nothing. An answer whose stream ended first posts whole: the pass's run
        is marked posting, so a Stop while it posts is told it came too late."""
        run = self.progress.runs[turn.turn_id]
        if run.source is not None:
            return run.source
        stream = asyncio.create_task(self._whole_answer(turn, req))
        stopped = asyncio.create_task(run.stopped.wait())
        alive = asyncio.create_task(self.progress.keep_alive(turn))
        try:
            done, _ = await asyncio.wait({stream, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if stream not in done:
                return run.source or "remote"
            answer = stream.result()
            run.posting = True
            return answer
        finally:
            stopped.cancel()
            alive.cancel()
            if not stream.done():
                stream.cancel()
                await asyncio.wait({stream}, timeout=STREAM_CLOSE_WAIT_S)

    async def _whole_answer(self, turn: Turn, req: AskRequest) -> AnswerResult:
        """Loom's answer once its stream ended; nothing before that is posted. Each step
        shows on the progress message."""
        answer = None
        async for event in self.loom.answer(req):
            if isinstance(event, Step):
                self.progress.show(turn, label_of(event))
            elif isinstance(event, FinalAnswer):
                answer = event.answer
        if answer is None:
            raise LoomFailure.empty(req)
        return answer

    async def _failed(self, turn: Turn, f: LoomFailure, kind: ConversationKind) -> None:
        if f.code == "NOT_APPLIED":
            # The answer did not echo the audience or the namespaces it was asked to read
            # for, as from a Loom too old to read them: it is not posted.
            await self._note(turn, "unavailable", {"request_id": turn.request_id}, kind=kind)
            if await self.finish(turn, "failed", "error", "audience_echo"):
                metrics.AUDIENCE_MISMATCH.add(1)
            return
        if f.code == "ANSWER_ALREADY_STARTED":
            metrics.LOOM_DUPLICATES.add(1, {"reason": bounded(f.reason)})
            # It ended: posted by whoever ran it, or lost on the way.
            if f.reason == "completed" and await self._resume(turn, run_id=f.run_id):
                return
        act = classify(
            f,
            help_pointer=self.cfg.ui.help_pointer,
            lease_ttl_s=self.cfg.store.lease_ttl_s,
            backoff_s=self._backoff(turn),
        )
        if isinstance(act, Retry):
            await self._retry(turn, act)
            return
        if isinstance(act, Requeue):
            await self._overloaded(turn, act, kind)
            return
        if act.entry == "unavailable":
            logs.warning(
                "loom_failed", turn_id=turn.turn_id, request_id=turn.request_id, error=f.code
            )
        await self._note(turn, act.entry, act.vars, kind=kind, run_id=f.run_id)
        settled = await self.finish(turn, "failed", act.outcome, act.reason, run_id=f.run_id)
        if settled and act.outcome == "misconfigured":  # once per turn, as it settles
            metrics.MISCONFIGURED_TURNS.add(1, {"reason": act.reason})
            vars = {"reason": act.reason, "request_id": turn.request_id}
            await alerts.owner_alert(
                self.store, self.adapter, self.cfg, "loom_misconfigured", act.reason, vars
            )
        if settled and act.entry == "revoked":
            metrics.REFUSALS.add(1, {"reason": act.reason})

    async def _overloaded(self, turn: Turn, act: Requeue, kind: ConversationKind) -> None:
        """Loom had no room: wait again with the attempt not counted, the turn's wait for
        a slot kept, or `busy` once the retry would end past `limits.queue_wait_s`. The
        progress message says queued first, while this pass leases the turn, so it never
        overwrites the steps of the replica that picks the turn next."""
        await self.progress.show_now(turn, QUEUED)
        if await self._stopped(turn):
            return
        kept = await self.store.requeue_kept(
            turn.turn_id,
            self.holder,
            retry_after_s=act.after_s,
            queue_wait_s=self.cfg.limits.queue_wait_s,
            reason=act.reason,
        )
        if kept:
            metrics.TURNS.add(1, {"event": "requeued"})
            metrics.REQUEUED.add(1, {"reason": act.reason})
            return
        await self._busy(turn, kind)

    async def _resume(self, turn: Turn, *, look: bool = True, run_id: str = "") -> bool:
        """Settle from the answer an earlier attempt posted; True when the turn settled.
        Only posts of the part "answer" count, so a note is never taken for the answer.
        The turn's record of its posts tells first; then, unless it holds the whole
        answer and when `look`, a read of the answer target finds the messages a kill
        kept from its record. Some of the answer's messages without the rest mean a lost
        lease stopped the posting part-way: Loom completed the answer, so asking again
        would be refused, and the lost-answer note takes the place of the rest, with no
        Loom request."""
        seqs = _answer_seqs(turn)
        if look and not whole(seqs):
            found = await self.adapter.find_post(self.answer_target(turn), turn.turn_id)
            for post in found:
                await self.store.add_posted(turn.turn_id, _item(post.posted, "answer", post.seq))
            seqs += [post.seq for post in found]
        if not seqs:
            return False
        if not whole(seqs):
            await self._lost_answer(turn, run_id=run_id)
            return True
        await self.finish(turn, "posted", "ok", "found_post", run_id=run_id)
        return True

    async def post(
        self,
        turn: Turn,
        target: Target,
        entry_id: str,
        vars: Mapping[str, str],
        *,
        part: Part,
        run_id: str = "",
        kind: ConversationKind | None = None,
        place: ir.Place | None = None,
    ) -> Posted | None:
        """Where a running turn posts every message but a composed answer, which goes
        through `post_parts`: the fence, the inventory entry rendered for the adapter, for
        its own visibility or `place`, the post with the metadata that marks it as the
        app's, then its record in `marks.posted`. A `private` entry is a reply in the
        question's thread of a direct conversation (`kind`; when unknown, the turn's event
        kind tells), and elsewhere a message only the asker sees, which carries no
        metadata, is not recorded and returns None."""
        if not await self.store.fence(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
            raise LeaseLost(turn.turn_id)
        payload = inventory.render(self.adapter, entry_id, vars, place=place)
        direct = kind == "direct" if kind is not None else turn.event_kind in _DIRECT_EVENTS
        if payload.place == "private" and not direct:
            await self.adapter.post_private(target, turn.requester, payload)
            return None
        metadata = {"type": POST_TYPE, "run_id": run_id, "turn_id": turn.turn_id, "part": part}
        posted = await self.adapter.post(target, payload, metadata=metadata)
        if part != "progress":
            await self.store.add_posted(turn.turn_id, _item(posted, part))
        return posted

    async def post_parts(
        self,
        turn: Turn,
        target: Target,
        entry_id: str,
        parts: Sequence[tuple[ir.Block, ...]],
        vars: Mapping[str, str],
        *,
        run_id: str,
        kind: ConversationKind | None = None,
        place: ir.Place | None = None,
        landed: Callable[[Posted], Awaitable[None]] | None = None,
    ) -> list[Posted]:
        """Post a composed entry's messages in order, as `Runner.post` posts one: before
        each the fence, so a lost lease posts nothing further; each with the metadata of
        the answer and its place in the set, `seq` `k/n`, then its record and `landed`.
        A refusal the platform would repeat, after a message landed, posts the
        lost-answer note in place of the rest (`_lost_answer`, `kind` as `Runner.post`
        takes it) and raises `AnswerLost`; a retried attempt finds the messages that
        landed (`_resume`)."""
        posted: list[Posted] = []
        for payload in inventory.render_parts(self.adapter, entry_id, parts, vars, place=place):
            if not await self.store.fence(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
                raise LeaseLost(turn.turn_id)
            if payload.omitted:
                metrics.RENDERER_OMISSIONS.add(1, {"kind": "block_cut"})
            seq = payload.vars["part"]
            metadata = {
                "type": POST_TYPE,
                "run_id": run_id,
                "turn_id": turn.turn_id,
                "part": "answer",
                "seq": seq,
            }
            try:
                post = await self.adapter.post(target, payload, metadata=metadata)
            except PlatformError as e:
                if e.retryable or not posted:
                    raise
                logs.warning("answer_part_refused", turn_id=turn.turn_id, error=e.code, detail=seq)
                try:
                    await self._lost_answer(turn, run_id=run_id, kind=kind)
                except PlatformError:
                    raise e from None
                raise AnswerLost(turn.turn_id) from e
            await self.store.add_posted(turn.turn_id, _item(post, "answer", seq))
            if landed is not None:
                await landed(post)
            posted.append(post)
        return posted

    async def _lost_answer(
        self, turn: Turn, *, run_id: str, kind: ConversationKind | None = None
    ) -> None:
        """The lost-answer note in place of the messages of the answer that never posted,
        where the answer goes and with the asker's pointer as any note (`_note`), and the
        turn settled `failed` with the reason `lost_answer`."""
        vars = {"request_id": turn.request_id}
        await self._note(turn, "lost_answer", vars, kind=kind, run_id=run_id)
        await self.finish(turn, "failed", "error", "lost_answer", run_id=run_id)

    async def post_stopped(self, turn: Turn) -> None:
        """`Stopped.` where the turn's answer would have gone."""
        target, place = self.answer_target(turn), audience.answer_place(turn.delivery)
        await self.post(turn, target, "stopped", {}, part="stopped", place=place)

    async def _end_stopped(self, turn: Turn, source: StopSource) -> None:
        await self.post_stopped(turn)
        await self.finish(turn, "posted", "stopped", source)

    async def _stopped(self, turn: Turn) -> bool:
        """End the turn when its asker's Stop reached this pass before it hands the turn
        back to wait; True when it did. A Stop after that finds the turn waiting and
        ends it, and one in between is seen when the turn is picked or its wait expires."""
        run = self.progress.runs.get(turn.turn_id)
        if run is None or run.source is None:
            return False
        await self._end_stopped(turn, run.source)
        return True

    async def stop_unleased(self, turn: Turn, source: StopSource) -> None:
        """End a turn that waits on its asker's Stop, with no Loom call: it is leased out
        of its wait, so of two Stops, or a Stop and a pick, one alone ends it, and a pass
        that picked it first sees the Stop. `Stopped.` is best effort."""
        if not await self.store.take_waiting(turn.turn_id, self.holder, self.cfg.store.lease_ttl_s):
            return
        try:
            await self.post_stopped(turn)
        except LeaseLost:
            return
        except PlatformError as e:
            logs.warning("stop_note_failed", turn_id=turn.turn_id, error=e.code)
        await self.finish(turn, "posted", "stopped", source)

    async def finish(
        self,
        turn: Turn,
        state: Literal["posted", "failed"],
        outcome: str,
        reason: str,
        *,
        run_id: str = "",
        marks: Mapping[str, Any] | None = None,
    ) -> bool:
        """End the turn under its request id; False when the lease was lost or the store
        could not be reached, in which case the reaper returns the turn and its next
        attempt resumes it."""
        try:
            settled = await self.store.settle(
                turn.turn_id,
                self.holder,
                state=state,
                outcome=outcome,
                reason=reason,
                run_id=run_id,
                request_id=turn.request_id,
                marks=marks or {},
            )
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
            return False
        metrics.TURNS.add(1, {"event": state if settled else "lease_lost"})
        if settled:
            metrics.ANSWERS.add(1, {"outcome": outcome, "reason": reason})
        logs.info(
            "turn_settled" if settled else "lease_lost",
            turn_id=turn.turn_id,
            state=state,
            attempts=turn.attempts,
            outcome=outcome,
            reason=reason,
            run_id=run_id,
            request_id=turn.request_id,
            latency_ms=int((datetime.now(UTC) - turn.posted_at).total_seconds() * 1000),
        )
        if settled:
            # After the terminal write, so a turn resumed after a crash here is never
            # answered twice; the sweep clears what this leaves.
            await self._settle(turn, END_MARK[state])
        return settled

    async def _settle(self, turn: Turn, end: EndMark, *, keep_run: bool = False) -> None:
        """Clear the turn's signals, best effort: the sweep retries what an ended turn
        left (`Progress.settle`)."""
        try:
            await self.progress.settle(turn, end, keep_run=keep_run)
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))

    async def maintain(self) -> None:
        """The reaper pass: lapsed leases back to `stored`, or `dead` at the limit. The
        settle sweep clears a dead turn's signals, so a platform slow to clear never
        delays the reaper."""
        for turn_id, state in await self.store.reap(self.cfg.store.max_attempts):
            if state == "dead":
                logs.warning("turn_dead", turn_id=turn_id, reason="max_attempts")

    async def _retry(self, turn: Turn, retry: Retry) -> None:
        """Back to `stored` for a later attempt after `retry`'s wait, unless the asker
        stopped the turn during this pass."""
        if not await self._stopped(turn):
            await self._requeue(
                turn, "stored", counted=True, reason=retry.reason, delay_s=retry.after_s
            )

    async def _requeue(
        self,
        turn: Turn,
        to: Literal["stored", "admitted"],
        *,
        counted: bool,
        reason: str,
        delay_s: float | None = None,
    ) -> None:
        """Release the turn for a later attempt. An unreachable store leaves the turn
        to the reaper."""
        try:
            state = await self.store.requeue(
                turn.turn_id,
                self.holder,
                to=to,
                counted=counted,
                delay_s=self._backoff(turn) if delay_s is None else delay_s,
                reason=reason,
                max_attempts=self.cfg.store.max_attempts,
            )
        except StoreUnavailable as e:
            logs.warning("store_unavailable", turn_id=turn.turn_id, error=str(e))
            return
        if state is None:
            metrics.TURNS.add(1, {"event": "lease_lost"})
        elif state == "dead":
            logs.warning("turn_dead", turn_id=turn.turn_id, attempts=turn.attempts, reason=reason)
            await self._settle(turn, "failed")
        else:
            metrics.TURNS.add(1, {"event": "requeued"})

    @staticmethod
    def _backoff(turn: Turn) -> float:
        return float(min(60, 5 * 2 ** max(turn.attempts - 1, 0)))


def _thread(turn: Turn) -> Target:
    """The question's thread, which a question at the top of a conversation starts."""
    return Target(turn.conversation, turn.thread_key or turn.message_key)


def _may_read_target(turn: Turn, info: ConversationInfo | None) -> bool:
    """Whether a resumed turn may read where its answer goes, so no thread of a
    conversation the app never answers in, such as a direct one of several people, is
    read. The asker's direct conversation, under `asker` delivery, always may. When the
    lookup failed, only a direct event's may, as in `Runner.post`: it comes only from a
    conversation of the asker and the app."""
    if turn.delivery == "asker":
        return True
    if info is None:
        return turn.event_kind in _DIRECT_EVENTS
    return info.kind != "group_direct" and not info.external


def _answer_seqs(turn: Turn) -> list[str]:
    """The place in the set of each answer message the turn's record of its posts holds,
    "" for one recorded without."""
    return [
        str(item.get("seq") or "") for item in posted_items(turn) if item.get("part") == "answer"
    ]


def whole(seqs: Sequence[str]) -> bool:
    """Whether the answer messages found, by their place in the set, are the whole
    answer: one without a place, as a build that posts an answer as one message posts
    it, or every part from 1 to n."""
    if "" in seqs:
        return True
    counts = {seq.partition("/")[2] for seq in seqs}
    if len(counts) != 1 or not (n := next(iter(counts))).isdigit():
        return False
    return set(seqs) == {f"{k}/{n}" for k in range(1, int(n) + 1)}


def _item(posted: Posted, part: str, seq: str = "") -> dict[str, str]:
    return posted_item(posted.conversation, posted.key, posted.kind, part, seq)
