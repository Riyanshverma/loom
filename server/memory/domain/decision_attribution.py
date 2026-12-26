"""Whether a quoted statement says who made a decision, who committed to carry it out, and
which date it is due: the checks a mined decision's people fields pass before they are
stored. The model proposes a person and a quote; these read each verb the quote holds in
the whole sentence that holds it, so a condition or a question the quote leaves out still
counts. A sentence ends at a closing mark, a blank line, a list item's line or the dot
after a lettered option ("plan B."); one line break alone continues it, as a wrapped line
does, and the dot of an initial or of a common abbreviation ("J.", "e.g.", "etc.") ends
none. A list item is also read with the sentence that introduces its list ("If staging is
green:"), unless that sentence asks a question. A statement in the first person names its
speaker. Pure: no I/O.

A decision maker is the subject of an attribution: "<P> decided", "<P> made the call",
"<P> signed off", "<P> approved", "we agreed with <P>'s call", or "I decided" said by P.
An owner is the subject of a commitment: "I will", "I'll", "<P> will", "<P> owns",
"assigned to <P>", and a due date is the date in that commitment's sentence. A person is
named by one to NAME_WORDS capitalised words; a pronoun, a group word ("we", "someone"),
people joined as a group ("Dana and Sam", "Dana, Sam and Lee") or a questioned sentence
names no one, nor does a sentence hedged, conditional or negated before its verb ("Maybe
Dana decided", "I think Dana approved it", "did not agree with <P>'s call", "Nobody agreed
with <P>'s call"), or for a commitment anywhere in it, in any of its clauses ("If the test
passes, I'll ship it", "is not assigned to <P>", "will, however, not take it"). What was
decided may itself be hedged or negated: "Dana decided we should wait" names Dana.
"""

from __future__ import annotations

import calendar
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import pairwise
from typing import Final

from server.memory.domain.decision_people import MONTHS

# not a setting: the most words a quoted name runs to ("Ana María López")
NAME_WORDS: Final = 3
# A line break before a blank line, read as "\n"; a line break with the list item's
# marker after it ("- ", "* ", "1. "), read as "\n-", "\n1." and the like; a common
# abbreviation with its dot ("etc.", an honorific's "Dr." only capitalised, so "40 ms."
# ends its sentence), or one of single letters each with its dot ("J.R.", "e.g.", an
# initial's "J."), whose dots end no sentence; a word, with apostrophes, dots and hyphens
# inside it ("O'Neil", "I'll"); or one mark.
_TOKEN: Final = re.compile(
    r"\n(?=[^\S\n]*\n)|\n[^\S\n]*(?:[-*+•]|\d+[.)])(?=[^\S\n])"
    r"|\b(?:(?i:etc|vs|approx|incl)|Mrs?|Ms|Dr|St|Jr|Sr)\."
    r"|\b(?:[^\W\d_]\.)+(?!\w)|[^\W_](?:[\w'’.-]*[^\W_])?|[^\w\s]"
)
# The first character of a word that ends a sentence: a closing mark, or a line break
# (`_TOKEN`). A hedge, a negation or a question is read across its commas.
_SENTENCE_END: Final = frozenset(".!?\n")
# A blank line's line break, as `_TOKEN` reads it; a list item's holds its marker too.
_BLANK_LINE: Final = "\n"
# Words a single letter names one of a set after ("plan B.", "option A."): that letter is
# no initial, so its dot ends the sentence.
_LABELLED: Final = frozenset(
    {
        *("plan", "option", "approach", "proposal", "variant", "version", "alternative"),
        *("choice", "path", "phase", "stage", "step", "part", "section", "scenario", "tier"),
    }
)
# The first person, alone or contracted with "have". "I'd" is a hedge: it reads "I would"
# as often as "I had".
_FIRST_PERSON: Final = frozenset({"i", "i've", "i’ve"})
_FIRST_PERSON_WILL: Final = frozenset({"i'll", "i’ll"})
# Words between a subject and its verb that leave the statement as it is.
_AUXILIARY: Final = frozenset(
    {"has", "have", "had", "just", "already", "finally", "officially", "also", "then", "now"}
)
# Capitalised words that open a sentence and name no person, and words that name no one
# person: a subject made only of them names no one.
_NOT_A_NAME: Final = frozenset(
    {
        *("so", "and", "but", "then", "also", "yes", "ok", "okay", "well", "now", "after"),
        *("since", "because", "when", "once", "today", "yesterday", "finally", "actually"),
        *("basically", "the", "a", "an", "this", "that", "our", "their", "my", "your"),
        *("his", "her", "its", "we", "they", "you", "he", "she", "it", "everyone"),
        *("everybody", "someone", "somebody", "nobody", "anyone", "anybody", "team"),
    }
)
# Words that join people into a group, which names no one person: "Dana and Sam decided".
_JOINERS: Final = frozenset({"and", "&", "or", "nor", "plus"})
# Words that name a person on the other side of a joiner ("Dana and I", "me or Sam"), beside
# a capitalised name.
_PERSON_WORDS: Final = frozenset(
    {"i", "me", "you", "he", "him", "she", "her", "we", "us", "they", "them"}
)
# Words that make a sentence no statement of what was decided or committed to, beside
# the conditions "as long as", "so long as" and "in case" (`_hedged`).
_HEDGES: Final = frozenset(
    {
        *("if", "unless", "whether", "assuming", "provided", "providing", "maybe"),
        *("perhaps", "probably", "possibly", "might", "should", "could", "would"),
        *("someone", "somebody", "anyone", "try", "trying", "hopefully", "hope", "likely"),
        *("i'd", "i’d"),
        # A belief or a guess about what happened or will: "I think Dana approved it".
        *("think", "thinks", "thought", "guess", "guessed", "suppose", "supposed"),
        *("believe", "believes", "believed", "assume", "assumed", "expect", "expected"),
    }
)
# The word pairs that mark those conditions.
_CONDITIONS: Final = frozenset({("long", "as"), ("in", "case")})
# Words that negate a clause, beside "no longer" and any "n't" contraction (`_negated`).
_NEGATIONS: Final = frozenset({"not", "never", "cannot"})
# The verbs that take up another person's call: "we agreed with <P>'s call".
_AGREEING: Final = frozenset({"agreed", "agree", "went", "go", "going"})
# Words that say no one took up a call ("Nobody agreed with <P>'s call", "Neither of us
# went with it"), beside "no one" (`_no_one`).
_NO_ONE: Final = frozenset({"nobody", "none", "neither"})
# Words and marks after which a clause of its own starts: "Nobody objected, so we went
# with <P>'s call" says who went with it in its last clause.
_CLAUSE_BREAKS: Final = frozenset({",", ";", "so", "but", "and"})
# The attribution verbs, each a run of words.
_MAKER_VERBS: Final = (
    ("decided",),
    ("made", "the", "call"),
    ("made", "the", "final", "call"),
    ("signed", "off"),
    ("approved",),
)


# The head line of an issue thread's document that names who the issue is assigned to.
ASSIGNEE_LINE: Final = "Assignee: "
# What an `Assignee:` line may hold for an issue no one is assigned, which names no one.
_NO_ASSIGNEE: Final = frozenset({"unassigned", "none", "nobody", "no one", "n/a", "-", "tbd"})
# The marks that list people in one value ("Dana, Sam", "Dana; Sam", "Dana / Sam").
_LIST_MARKS: Final = frozenset(",;/")


def _scan(text: str) -> tuple[list[str], list[int]]:
    """The words of `text` (`_TOKEN`) and the character each starts at, each word a slice
    of `text`. A letter with its dot after a word of `_LABELLED` is the letter, then the
    dot that ends its sentence."""
    words: list[str] = []
    starts: list[int] = []
    for m in _TOKEN.finditer(text):
        word, at = m.group(), m.start()
        if len(word) == 2 and word[1] == "." and words and words[-1].casefold() in _LABELLED:
            words += [word[0], "."]
            starts += [at, at + 1]
        else:
            words.append(word)
            starts.append(at)
    return words, starts


def _quoted_words(text: str, quoted: tuple[int, int] | None) -> tuple[list[str], range]:
    """The words of `text`, and the indices of those that start inside its character range
    `quoted` (every one for None)."""
    words, starts = _scan(text)
    if quoted is None:
        return words, range(len(words))
    return words, range(bisect_left(starts, quoted[0]), bisect_left(starts, quoted[1]))


def _capitalised(word: str) -> bool:
    return word[:1].isupper()


def _ends(word: str) -> bool:
    """Whether `word` ends a sentence: a closing mark, a blank line or a list item's line."""
    return word[:1] in _SENTENCE_END


def _line_break(word: str) -> bool:
    """Whether `word` is a blank line's or a list item's line break (`_TOKEN`)."""
    return word[:1] == "\n"


def _item(word: str) -> bool:
    """Whether `word` is a list item's line break, its marker with it."""
    return _line_break(word) and word != _BLANK_LINE


def _sentence(words: Sequence[str], at: int) -> tuple[int, int]:
    """[start, end) of the sentence holding word `at`, its closing mark at `end`."""
    start = at
    while start > 0 and not _ends(words[start - 1]):
        start -= 1
    end = at
    while end < len(words) and not _ends(words[end]):
        end += 1
    return start, end


def _lead_in(words: Sequence[str], start: int) -> Sequence[str]:
    """The words that introduce the list whose item holds the sentence starting at word
    `start`: the last sentence before the list's first item, blank lines between items
    aside, less its closing mark ("If staging is green:" of "If staging is green:\\n- I'll
    run it\\n- Sam will test it", "If staging is green, here is the plan" of "If staging
    is green, here is the plan.\\n- I'll run it"); none for a question, which leads into
    its answers, nor for a sentence in no list item."""
    at, listed = start, False
    while True:
        brk = at - 1
        while brk >= 0 and not _line_break(words[brk]):
            brk -= 1
        # An earlier item of the list, or a blank line just before an item, leads on.
        if brk < 0 or not (_item(words[brk]) or (listed and brk == at - 1)):
            break
        at, listed = brk, True
    if not listed:
        return ()
    if at > 0 and words[at - 1] in (".", "!"):
        at -= 1
    lead = at
    while lead > 0 and not _ends(words[lead - 1]):
        lead -= 1
    return words[lead:at]


def _negated(words: Sequence[str]) -> bool:
    """Whether `words` hold a negation: "not", "never", "cannot", "no longer" or an "n't"
    contraction."""
    folded = [w.casefold().replace("’", "'") for w in words]
    if any(w in _NEGATIONS or w.endswith("n't") for w in folded):
        return True
    return ("no", "longer") in pairwise(folded)


def _no_one(words: Sequence[str]) -> bool:
    """Whether `words` say no one: "nobody", "none", "neither" or "no one"."""
    folded = [w.casefold() for w in words]
    return not _NO_ONE.isdisjoint(folded) or ("no", "one") in pairwise(folded)


def _hedged(words: Sequence[str]) -> bool:
    """Whether `words` hold a hedge or a condition: a word of `_HEDGES`, "as long as", "so
    long as" or "in case"."""
    folded = [w.casefold() for w in words]
    return not _HEDGES.isdisjoint(folded) or not _CONDITIONS.isdisjoint(pairwise(folded))


def _plain(words: Sequence[str], at: int, *, whole: bool = False) -> bool:
    """Whether the sentence holding word `at` states what it says: no hedge, condition or
    negation before word `at` (in any of its clauses, when `whole`) or in the sentence that
    introduces its list (`_lead_in`), and no question."""
    start, end = _sentence(words, at)
    read = [*_lead_in(words, start), *words[start : end if whole else at]]
    if _hedged(read) or _negated(read):
        return False
    return end == len(words) or words[end] != "?"


def _name(words: Sequence[str]) -> str:
    """The person a run of capitalised words names: the run less the sentence openers
    and group words before it; '' when nothing is left or a group word ends it."""
    run = list(words)
    while run and run[0].casefold() in _NOT_A_NAME:
        run.pop(0)
    if not run or any(w.casefold() in _NOT_A_NAME for w in run):
        return ""
    return " ".join(run)


def _joined(words: Sequence[str], at: int, step: int) -> bool:
    """Whether word `at` joins a subject to another person, the word `step` from it: "Dana
    and Sam", "me or Lee". "We reviewed it and Dana decided" joins two clauses, not two
    people."""
    other = at + step
    if not (0 <= at < len(words) and 0 <= other < len(words)):
        return False
    if words[at].casefold() not in _JOINERS:
        return False
    return _capitalised(words[other]) or words[other].casefold() in _PERSON_WORDS


def _subject_before(words: Sequence[str], verb: int, speaker: str) -> tuple[str, bool]:
    """The person the words just before word `verb` name, auxiliaries aside, and whether
    in the first person: the speaker for `I`, else up to NAME_WORDS capitalised words; ''
    for none, or for people joined as a group."""
    i = verb - 1
    while i >= 0 and words[i].casefold() in _AUXILIARY:
        i -= 1
    if i >= 0 and words[i].casefold() in _FIRST_PERSON:
        return ("", False) if _joined(words, i - 1, -1) else (speaker, True)
    end = i + 1
    while i >= 0 and end - i <= NAME_WORDS and _capitalised(words[i]):
        i -= 1
    return ("", False) if _joined(words, i, -1) else (_name(words[i + 1 : end]), False)


def _listed_after(words: Sequence[str], at: int) -> bool:
    """Whether word `at`, just after a subject, joins it to another person: a joiner
    (`_joined`), or a list's comma before a capitalised word or a joiner ("Dana, Sam and
    Lee", "me, and Lee")."""
    if at < len(words) and words[at] == ",":
        following = words[at + 1] if at + 1 < len(words) else ""
        return _capitalised(following) or following.casefold() in _JOINERS
    return _joined(words, at, 1)


def _subject_after(words: Sequence[str], at: int, speaker: str) -> str:
    """The person the words from word `at` on name: the speaker for `me`, else up to
    NAME_WORDS capitalised words; '' for none, or for people joined as a group."""
    if at < len(words) and words[at].casefold() == "me":
        return "" if _listed_after(words, at + 1) else speaker
    end = at
    while end < len(words) and end - at < NAME_WORDS and _capitalised(words[end]):
        end += 1
    return "" if _listed_after(words, end) else _name(words[at:end])


def _possessor(word: str) -> str:
    """`Dana` of `Dana's`; '' for a word that is no possessive."""
    for mark in ("'s", "’s"):
        if word.endswith(mark) and len(word) > len(mark):
            return word[: -len(mark)]
    return ""


def _call_at(words: Sequence[str], at: int) -> str:
    """The person of "<agreed|went|go> with <P>'s call" or "... with <P>'s final call", its
    "call" word `at`; '' for none, and where the clause of its agreeing verb says no one
    agreed ("Nobody agreed with <P>'s call", "Neither of us went with <P>'s call"): its
    words after the last comma, semicolon or clause joiner before the verb, else, for an
    aside that ends just before it, the sentence's words before it."""
    p = at - 2 if at >= 2 and words[at - 1].casefold() == "final" else at - 1
    owner = _possessor(words[p]) if p >= 0 else ""
    if not owner:
        return ""
    i = p - 1
    while i >= 0 and p - i < NAME_WORDS and _capitalised(words[i]):
        i -= 1
    if i < 1 or words[i - 1].casefold() not in _AGREEING or words[i].casefold() != "with":
        return ""
    start, clause = _sentence(words, i)[0], i - 1
    while clause > start and words[clause - 1].casefold() not in _CLAUSE_BREAKS:
        clause -= 1
    if clause == i - 1:
        # An aside just before the verb: "None of us, in the end, went with <P>'s call".
        clause = start
    if _no_one(words[clause : i - 1]):
        return ""
    return _name([*words[i + 1 : p], owner])


def explicit_makers(
    text: str, speaker: str, quoted: tuple[int, int] | None = None
) -> tuple[str, ...]:
    """Everyone `text` says made the decision, in the order it says so, each at an
    attribution verb inside its character range `quoted` (anywhere for None): the verb's
    subject, the speaker for one in the first person, or the person whose call was agreed
    with. A verb names no one when its subject is no one person, or in a questioned
    sentence or one hedged, conditional or negated before it, the words outside `quoted`
    included. A hedge or a negation after the verb is what was decided, and leaves the
    attribution ("Dana decided we should not ship")."""
    words, inside = _quoted_words(text, quoted)
    folded = [w.casefold() for w in words]
    named: list[str] = []
    for at in inside:
        if folded[at] == "call":
            who = _call_at(words, at)
        elif any(tuple(folded[at : at + len(verb)]) == verb for verb in _MAKER_VERBS):
            who = _subject_before(words, at, speaker)[0]
        else:
            continue
        if who and _plain(words, at):
            named.append(who)
    return tuple(dict.fromkeys(named))


def _committed(words: Sequence[str], at: int, speaker: str) -> str | None:
    """Whom word `at` commits as a commitment's verb: "I will", "I'll" and "I own" the
    speaker, "<P> will" and "<P> owns" P, "assigned to <P>" (or "to me") P; '' for a
    commitment made by a group word or no one; None for a word that is no such verb."""
    folded = words[at].casefold()
    if folded in _FIRST_PERSON_WILL:
        return "" if _joined(words, at - 1, -1) else speaker
    if folded in ("will", "owns", "own"):
        who, first = _subject_before(words, at, speaker)
        return None if folded == "own" and not first else who
    if folded == "assigned" and at + 1 < len(words) and words[at + 1].casefold() == "to":
        return _subject_after(words, at + 2, speaker)
    return None


def commitments(text: str, speaker: str, quoted: tuple[int, int] | None = None) -> tuple[str, ...]:
    """Everyone `text` commits to carry the decision out, in the order it says so, each at
    a commitment's verb (`_committed`) inside its character range `quoted` (anywhere for
    None). A commitment names no one when hedged, conditional or questioned, with a
    negation anywhere in its sentence, the words outside `quoted` included, or made by a
    group word or no one."""
    words, inside = _quoted_words(text, quoted)
    named = (
        who
        for at in inside
        if (who := _committed(words, at, speaker)) and _plain(words, at, whole=True)
    )
    return tuple(dict.fromkeys(named))


def due_committer(text: str, at: int, speaker: str) -> str:
    """Who committed to the date worded at character `at` of `text`: whom the commitment's
    verb (`_committed`) of its sentence nearest before it commits, else the first after it
    ("By Friday, I'll ship it"), so "Sam will review it and I'll ship it Friday" ties
    Friday to the speaker, never to Sam. '' when that verb commits no one person, when the
    sentence holds none ("I'll update the form. Legal needs it by Friday."), and when it
    is hedged, conditional, negated or questioned ("If the test passes, I'll ship it
    Friday", "Can we have it by Friday?")."""
    words, starts = _scan(text)
    if not words:
        return ""
    date_at = min(bisect_left(starts, at), len(words) - 1)
    start, end = _sentence(words, date_at)
    verbs = [
        (verb, who)
        for verb in range(start, end)
        if (who := _committed(words, verb, speaker)) is not None
    ]
    if not verbs:
        return ""
    before = [v for v in verbs if v[0] < date_at]
    verb, who = before[-1] if before else verbs[0]
    return who if who and _plain(words, verb, whole=True) else ""


_WEEKDAYS: Final = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_FRIDAY: Final = 4


def _end_of_week(today: date) -> date:
    return today + timedelta(days=(_FRIDAY - today.weekday()) % 7)


def _next_week(today: date) -> date:
    return today + timedelta(days=7 - today.weekday())


def _end_of_month(today: date) -> date:
    return today.replace(day=calendar.monthrange(today.year, today.month)[1])


def _weekday(day: int) -> Callable[[date], date]:
    """The next such day after `today`, never `today` itself."""
    return lambda today: today + timedelta(days=(day - today.weekday()) % 7 or 7)


# Each relative phrase a due date may be quoted as, and the day it names from the day it
# was said on.
_RELATIVE: Final[dict[str, Callable[[date], date]]] = {
    "today": lambda today: today,
    "tomorrow": lambda today: today + timedelta(days=1),
    "end of week": _end_of_week,
    "end of the week": _end_of_week,
    "end of this week": _end_of_week,
    "next week": _next_week,
    "end of month": _end_of_month,
    "end of the month": _end_of_month,
    "end of this month": _end_of_month,
    **{name: _weekday(i) for i, name in enumerate(_WEEKDAYS)},
}
# A due date's whole wording: a date or a phrase, after a "by" or an "on" and a "the" or a
# "this". A phrase inside a longer one ("the end of next week", "Friday after next") is
# other wording, never the shorter phrase's date.
_DUE: Final = re.compile(
    r"(?:(?:by|on)\s+)?(?:(?:the|this)\s+)?(?:(?P<iso>\d{4}-\d{2}-\d{2})|(?P<rel>"
    + "|".join(re.escape(p).replace(r"\ ", r"\s+") for p in _RELATIVE)
    + r"))",
    re.IGNORECASE,
)


def resolve_due(text: str, said_at: datetime | None, tz: tzinfo) -> date | None:
    """The date `text` names as a whole, less a leading "by" or "on", a "the" or "this"
    and closing marks: an ISO date as written; a day name as the next such day after the
    day `said_at` falls on in `tz`; `today`, `tomorrow`, `end of week` (its Friday), `next
    week` (its Monday) and `end of month` from that day; a said time with no zone is
    UTC's. None for any other wording ("by the end of next week", "Friday after next"),
    and for a relative one with no said time."""
    m = _DUE.fullmatch(text.strip().rstrip(".,;:!").rstrip())
    if m is None:
        return None
    if m.group("iso"):
        try:
            return date.fromisoformat(m.group("iso"))
        except ValueError:
            return None
    if said_at is None:
        return None
    phrase = " ".join(m.group("rel").split()).casefold()
    said = said_at if said_at.tzinfo is not None else said_at.replace(tzinfo=UTC)
    return _RELATIVE[phrase](said.astimezone(tz).date())


# The names of a day: a weekday or a month.
_DAY_NAMES: Final = frozenset({*_WEEKDAYS, *MONTHS, *(m[:3] for m in MONTHS), "sept"})
# The periods and relative days a date's wording may also end at: "next" and "last" end
# "Friday after next" and "Friday before last".
_PERIODS: Final = frozenset(
    {"today", "tomorrow", "week", "weeks", "month", "months", "next", "last"}
)
# The numbers that name a day of their own: an ISO date or an ordinal ("the 13th").
_DAY_NUMBER: Final = re.compile(r"\d{4}-\d{2}-\d{2}|\d+(?:st|nd|rd|th)")
# Words that place a day against another, before it ("early next week", "the end of the
# month", "every Friday") or between two ("a week from Friday").
_PLACERS: Final = frozenset(
    {
        *("end", "following", "after", "before", "from", "until", "till", "every"),
        *("coming", "early", "mid", "late"),
    }
)
# Words and marks that join two date words into one wording ("Friday or Monday", "the end
# of the week", "Friday, March 20", "Friday (March 20)"), and end it anywhere else ("by
# Friday on the main branch", "by Friday, so QA can test it").
_DATE_GLUE: Final = frozenset(
    {"by", "on", "the", "this", "of", "and", "or", "to", "through", "&", "/", ",", "(", ")"}
)
# The marks among them, crossed only to an anchor (`_anchor`): "by Friday, before the
# freeze" and "early, by Friday" read as "Friday".
_DATE_MARKS: Final = frozenset(",()")


def _anchor(words: Sequence[str], i: int) -> bool:
    """Whether folded word `i` names a day or a period that a date's wording may end at: a
    day's name or a period (`_PERIODS`), a day's number (`_DAY_NUMBER`) or a number beside
    a day's name ("March 20", "20 March", "Friday 13"), never a count ("Friday, 3 days
    before the freeze")."""
    word = words[i]
    if not word[:1].isdigit():
        return word in _DAY_NAMES or word in _PERIODS
    beside = (words[j] for j in (i - 1, i + 1) if 0 <= j < len(words))
    return _DAY_NUMBER.fullmatch(word) is not None or not _DAY_NAMES.isdisjoint(beside)


def _widen(words: Sequence[str], at: int, step: int) -> int:
    """The farthest word of the date wording from folded word `at`, `step` by `step`: a
    word of `_DATE_GLUE` is crossed only on the way to an anchor (`_anchor`) or a placer
    (`_PLACERS`), a mark only to an anchor. Behind `at` a placer joins the wording, since
    it places the day after it ("next Friday", "early next week"); ahead of `at` only on
    the way to an anchor ("Friday after next", "Friday of the following week"), so "by
    Friday before the freeze" reads as "Friday"."""
    i = at + step
    while 0 <= i < len(words):
        marked = False
        while 0 <= i < len(words) and words[i] in _DATE_GLUE:
            marked = marked or words[i] in _DATE_MARKS
            i += step
        if not 0 <= i < len(words):
            break
        if _anchor(words, i):
            at = i
        elif marked or words[i] not in _PLACERS:
            break
        elif step < 0:
            at = i
        i += step
    return at


def due_wording(text: str, found: tuple[int, int]) -> tuple[int, int]:
    """[start, end) in `text` of the whole date wording around its character range
    `found`: the words the range touches, widened to the farthest date word on each side
    (`_widen`), so a model's cut of a longer wording reads as that wording ("Friday" of
    "Friday after next" or of "on Fridays", "next week" of "by the end of next week"),
    which `resolve_due` reads as no date. `found` as it is when it touches no word."""
    words, starts = _scan(text)
    # The word the range starts in, else the first after it; the last that starts in it.
    first = bisect_right(starts, found[0]) - 1
    if first < 0 or starts[first] + len(words[first]) <= found[0]:
        first += 1
    last = bisect_left(starts, found[1]) - 1
    if first > last:
        return found
    # Folded, less the verb "may", which is no month: "I'll ship it Friday and may need help".
    folded = ["" if w == "may" else w.casefold() for w in words]
    first, last = _widen(folded, first, -1), _widen(folded, last, 1)
    return starts[first], starts[last] + len(words[last])


def _one_person(value: str) -> bool:
    """Whether an `Assignee:` value names one person: not a list ("Dana, Sam", "Dana and
    Sam") nor a placeholder for no one ("Unassigned", "none")."""
    if value.casefold() in _NO_ASSIGNEE:
        return False
    words, _starts = _scan(value)
    return not any(w in _LIST_MARKS or w.casefold() in _JOINERS for w in words)


def issue_assignee(text: str) -> str | None:
    """The one person an issue thread's document names as its assignee: the head lines
    (those before the first blank line) hold exactly one `Assignee: <name>` line, and its
    name is one person's (`_one_person`). None when they name none, or two or more. A
    writer leaves the line out for an issue no one is assigned."""
    end = text.find("\n\n")
    head = (text if end < 0 else text[:end]).splitlines()
    named = {
        line.removeprefix(ASSIGNEE_LINE).strip() for line in head if line.startswith(ASSIGNEE_LINE)
    }
    named.discard("")
    if len(named) != 1:
        return None
    (name,) = named
    return name if _one_person(name) else None
