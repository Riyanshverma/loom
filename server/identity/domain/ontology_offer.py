"""What memory extraction offers a model call: the namespace's accepted entity types and the
verbs memory facts use, at most `OFFERED_ONTOLOGY_NAMES` of each per input
(docs/features/entity-graph.md#entity-types).

While every type and every verb fits, each input is offered all of them in name order, so
the extraction's system prompt is the same for every input of the namespace and the
provider keeps its prefix cached. Past the cap the offer is the input's own: the types
whose name or alias the input names, in the order it names them, then the parent types of
those, then the rest by name; the verbs the same way, without the parent step. An input is
one text or several, such as the values one call carries, each read on its own. A name is
found as delivery finds one (`vocabulary_match.Matcher` over `vocabulary_fold`), but
without the common-word guard: the guard keeps a common word from delivering a term's
notes, while here a match only moves a term up the list. Types and verbs are matched apart:
the longest key wins a span, so in one matcher a verb such as `customer_of` would hide the
type `customer` in "a customer of Globex".

Pure. `ontology_layers.derive` builds each snapshot's `Offerable`; `offer` reads it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Final, NamedTuple

from server.identity.domain.vocabulary_fold import fold_tokens
from server.identity.domain.vocabulary_match import Matcher, MatchKey, match_text, words

if TYPE_CHECKING:
    from server.identity.domain.ontology_layers import OntologySnapshot

# The entity types, and the verbs, one input is offered.
# not a setting: the size of the prompt block, which answers name as `offered_per_input`
OFFERED_ONTOLOGY_NAMES: Final = 20
# The aliases an offered type shows, the first in stored order; every alias matches.
ALIASES_SHOWN: Final = 3


class OfferedType(NamedTuple):
    name: str
    description: str
    aliases: tuple[str, ...]  # the first ALIASES_SHOWN, in stored order
    parent: str  # its accepted parent type; '' for a top-level type


@dataclass(frozen=True)
class Offerable:
    """Every type and verb a namespace's extraction may offer, each kind by name, and the
    spellings an input names them by."""

    types: tuple[OfferedType, ...]
    verbs: tuple[str, ...]
    # every alias of each type, aligned with `types`, and of each verb, with `verbs`
    type_aliases: tuple[tuple[str, ...], ...]
    verb_aliases: tuple[tuple[str, ...], ...]
    # Held while that matcher is built: offers of one snapshot run in threads at once, and
    # each would build it again before the first build is kept. One lock per matcher, so
    # an offer inline on the event loop never waits for the build of a matcher it skips.
    _type_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    _verb_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    def per_input(self, cap: int = OFFERED_ONTOLOGY_NAMES, *, verbs: bool = True) -> bool:
        """Whether an input's offer is its own, which reads its text: past `cap` types or,
        when verbs are offered, verbs, with a type to offer."""
        many_verbs = verbs and len(self.verbs) > cap
        return bool(self.types) and (len(self.types) > cap or many_verbs)

    # Each matcher is built on the first offer past the cap, so a namespace whose terms all
    # fit never folds a spelling for it.
    @property
    def type_matcher(self) -> Matcher:
        """The match keys of every type's name and aliases, entry `i` being `types[i]`."""
        return self._built(
            "_type_matcher",
            self._type_lock,
            lambda: _matcher((t.name for t in self.types), self.type_aliases),
        )

    @property
    def verb_matcher(self) -> Matcher:
        """The match keys of every verb's name and aliases, entry `i` being `verbs[i]`."""
        return self._built(
            "_verb_matcher", self._verb_lock, lambda: _matcher(self.verbs, self.verb_aliases)
        )

    def _built(self, name: str, lock: threading.Lock, build: Callable[[], Matcher]) -> Matcher:
        """The matcher kept under `name`, built once under `lock` by the first caller; one
        already built is read without the lock."""
        kept: Matcher | None = self.__dict__.get(name)
        if kept is None:
            with lock:
                kept = self.__dict__.get(name)
                if kept is None:
                    kept = self.__dict__[name] = build()
        return kept

    @cached_property
    def by_name(self) -> Mapping[str, OfferedType]:
        return {t.name: t for t in self.types}


def _matcher(names: Iterable[str], aliases: Sequence[tuple[str, ...]]) -> Matcher:
    """The match keys of each name and its aliases, entry `i` being the `i`th name."""
    keys: list[MatchKey] = []
    for i, (name, spellings) in enumerate(zip(names, aliases, strict=True)):
        folds: dict[tuple[str, ...], str] = {}
        for spelling, alias in ((name, ""), *((a, a) for a in spellings)):
            if tokens := fold_tokens(spelling):
                folds.setdefault(tokens, alias)
        keys.extend(MatchKey(tokens, False, i, alias) for tokens, alias in folds.items())
    return Matcher(keys)


class Offer(NamedTuple):
    """What one input is offered, at most the cap of each kind."""

    types: tuple[OfferedType, ...]
    verbs: tuple[str, ...]
    # Ordered by the input (past the cap): the block goes with the input, not into the
    # system prompt every input of the namespace shares.
    per_input: bool = False


NOTHING: Final = Offerable((), (), (), ())
NO_OFFER: Final = Offer((), ())


def build(
    types: Iterable[tuple[str, str, Sequence[str], str]],
    verbs: Iterable[tuple[str, Sequence[str]]],
) -> Offerable:
    """The offerable terms, from each type as (name, description, aliases, parent type) and
    each verb as (name, aliases), every alias in stored order."""
    typed = sorted(types)
    named = sorted(verbs)
    return Offerable(
        types=tuple(
            OfferedType(name, description, tuple(aliases[:ALIASES_SHOWN]), parent)
            for name, description, aliases, parent in typed
        ),
        verbs=tuple(name for name, _ in named),
        type_aliases=tuple(tuple(aliases) for _, _, aliases, _ in typed),
        verb_aliases=tuple(tuple(aliases) for _, aliases in named),
    )


def offer(
    snap: OntologySnapshot, *texts: str, cap: int = OFFERED_ONTOLOGY_NAMES, verbs: bool = True
) -> Offer:
    """What an input of `texts` is offered: every type and verb in name order while both
    fit `cap`, else the input's own offer (the module's docstring), `cap` of each. Nothing
    without an accepted type: the prompt takes no block without one. Past the cap each text
    is read on its own up to `MATCH_TEXT_CHARS`, so a long text never hides the names of
    the texts after it, and the names found keep text order, text after text: O(total
    length). With `verbs` false the offer holds types alone, and no verb is matched or
    counted toward the cap."""
    able = snap.offerable
    offered_verbs = able.verbs if verbs else ()
    if not able.per_input(cap, verbs=verbs):
        return Offer(able.types, offered_verbs) if able.types else NO_OFFER
    named_types: list[str] = []
    named_verbs: list[str] = []
    for text in texts:
        ws = words(match_text(text))  # folded once for both matchers; matches in text order
        named_types += (able.types[m.entry].name for m in able.type_matcher.scan_words(ws).found)
        if verbs:
            named_verbs += (able.verbs[m.entry] for m in able.verb_matcher.scan_words(ws).found)
    # A name two texts give keeps its first place.
    named_types, named_verbs = list(dict.fromkeys(named_types)), list(dict.fromkeys(named_verbs))
    # The named types' parent types follow them, each type's nearest first.
    above = [p for name in named_types for p in snap.types.chain(name)[1:]]
    first = list(dict.fromkeys([*named_types, *above]))[:cap]
    types = _then_by_name(first, (t.name for t in able.types), cap)
    return Offer(
        types=tuple(able.by_name[name] for name in types),
        verbs=tuple(_then_by_name(named_verbs[:cap], offered_verbs, cap)),
        per_input=True,
    )


def _then_by_name(first: list[str], every: Iterable[str], cap: int) -> list[str]:
    """`first`, then the names of `every` (in name order) it does not hold, `cap` in all."""
    out = list(first)
    taken = set(first)
    for name in every:
        if len(out) >= cap:
            break
        if name not in taken:
            out.append(name)
    return out
