# Links

A link is an item's statement that it names another item: an issue a change closes, a
commit a page cites, a ticket a thread mentions. This page covers reference rules, the
patterns that find such references in stored text: how a rule is written, how it
compiles, the order a match runs in, what each drop reason means, why a scan is linear
in the text, and the rules Loom ships. It then covers the
[relation registry](#relation-registry): what each relation a link can name means in a
namespace; the [tables](#tables-and-keys) a link, an alias, a facet value and a
derivation record are stored in; the [addresses](#addresses) and address keys they name;
how `knowledge.get` [reads an item's links](#reading-links); the typed
[facets](#facets) a source profile reads of its items; the
[target checks](#target-checks) that record whether each link's target resolves, and the
[report of unresolved references](#coverage-unresolved-references) a namespace admin reads
of them; and how [erasure](#erasure) and a privacy purge remove them.

Reference rules are pure code with no I/O and no settings: a caller hands
`server/knowledge/domain/reference_rules.py` a rule and a text and reads the matches.
A source profile's [reference extractors](#reference-extractors) run them in the sync's
derive, which stores the links and mentions they find.

## Reference rules

A reference rule is data, a `ReferenceRule`, so a deployment adds the forms its own
text uses without a code change, and the code holds no host, template or organisation
name (`tests/unit/test_extraction_literals.py`).

| Field            | Holds                                                                                                                                                                |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`, `version`  | The rule's name (lower case, at most 48 characters) and its version                                                                                                  |
| `pattern`        | An RE2 pattern of at most 1,000 characters, with named groups for the values the address needs                                                                       |
| `case_sensitive` | Whether the pattern and its negative patterns match case; default `true`                                                                                             |
| `applies_to`     | The item kinds, fields (`title`, `body`), sections and authors the rule reads; the caller applies it                                                                 |
| `address`        | `template` with `{field}` placeholders (at most 512 characters), `context` (`container` or `none`) and `lower`, the fields lower-cased before the template is filled |
| `validators`     | Up to 8 checks of one capture each: `known_set`, `range` or `checksum` (`luhn`, `mod97`, `mod11`)                                                                    |
| `exclusions`     | `fenced_code`, `html_comments`, `quotes`, `negation_window`, `negative_patterns` and `line_start`                                                                    |
| `output`         | Up to 4 outputs: `link` (a relation), `mention` (an entity kind and a capture) or `key` (a key kind and a capture)                                                   |

Alternatives that capture one field name their groups `name`, `name_1` … `name_9`; the
first non-empty one fills `{name}`. With `context: container`, a placeholder the match
leaves empty takes the item's own container field (its owner and repository, for
example), and the match is bare.

### Compile

`compile(rule, context_fields=...)` builds the rule's RE2 programs and checks its
template. Every refusal is a `ValidationError` (422) whose `detail.reason` says why and
whose `detail.field` names the rule's part:

| `reason`            | When                                                                                                                                                                                                                                                                                                                                                             |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pattern_invalid`   | RE2 refuses the pattern (a backreference, lookaround or a syntax error), the pattern holds `\C` or a lone surrogate, a group name opens two groups, the pattern matches empty text, or a negative pattern names a group, which nothing fills. A refusal that names a fragment sets `refused` to it and `position` to where it first stands in the rule's pattern |
| `pattern_too_large` | The pattern, the negation window's terms, a negative pattern or the negative patterns together compile to more than 4,096 RE2 instructions, or past RE2's 8 MiB memory bound. Split the rule in two, use fewer or shorter negation terms, or shorten or drop a negative pattern                                                                                  |
| `template_field`    | The template has surrounding blanks, a control character or an unmatched brace, a placeholder is not a field name or is neither a group nor a container field, a `lower` entry is not a placeholder, or a validator or output capture is neither a group nor a placeholder                                                                                       |

The rule's own pattern compiles first, so a refusal is RE2's over the rule's text. With
`line_start`, the pattern is then wrapped so the reference starts its line, after blanks
or a list bullet. RE2 reads a `\Q` that no `\E` closes as text to the pattern's end, so
such a pattern gets its `\E` before it is wrapped, or joined with the rule's other
negative patterns, and means what it meant alone. A pattern that matches empty text
anywhere, such as `x*` or `\b`, is refused: an empty match names nothing, and one at
every position would spend the item's scan budget. RE2's `\C` matches one byte of a
character's UTF-8, so a match could split a character; it is refused in every pattern a
rule holds, and `.` matches one character.

`compile_pattern` is the one entry for any other RE2 pattern a source profile carries,
and holds it to the same bounds: RE2's memory bound, 4,096 instructions and no `\C`.
`compiled_json` caches compiled rules by their canonical JSON (`canonical_json`), and
the 16-hex `digest` names that JSON. The canonical JSON leaves out every field at its
default, so a field a later build adds with a default changes no stored rule's digest,
and builds N-1 and N digest a rule alike. The cache holds at most 64 rules, and RE2
keeps each of the four programs a rule searches within its 8 MiB memory bound, so the
cache holds at most 2 GiB.

### Match order

`prepare(text)` reads a text once for every rule of its item, and encodes it to UTF-8
once for every rule's search. A lone surrogate, which JSON can carry and UTF-8 cannot
hold, reads as `?`, so every offset stays the text's own.
`match(compiled, prepared, context, budget)` then takes each candidate in text order:

1. The candidate spends one of the item's scan budget. With none left, the scan stops
   and the result is `saturated`.
2. A candidate longer than 2,048 characters is dropped `too_long` before its groups are
   read.
3. Exclusions apply where the reference starts: at the candidate's start, or with
   `line_start` past the blanks and bullet before it, which the candidate's groups give.
   The first that applies wins: past the bound of a scan of a structure the rule
   excludes (`excluded_saturated`), in fenced or inline code (`excluded_code`), in an HTML
   comment (`excluded_comment`), on a line starting with `>` (`excluded_quote`), a
   negation term in the window before the reference (`excluded_negation`), or a negative
   pattern on the reference's line, at most 200 characters each side (`excluded_pattern`).
4. Its groups are read over the candidate alone, with the whole text as context, so
   `^`, `$` and `\b` at its ends hold as they did in the whole text.
5. Each placeholder takes its capture, else the item's container field; one with
   neither drops the match as `unknown_container`. The `lower` fields are lower-cased,
   and the validators and outputs read each template field as the address holds it.
6. Validators run in order and the first failure wins: a value outside the known set or
   failing its checksum is `invalid`; a `range` value that is not a number or below `min`
   is `invalid`, and one above the container's highest known number plus `margin` is
   `out_of_range`. A mention or key whose capture the match left empty names nothing,
   and is `invalid` too.
7. The template is filled. A value holding a blank, a control character or a brace, or
   an address past 2,048 characters, is `template_invalid`.
8. The outputs are built; a mention's or key's value is its capture, casefolded.
9. A match whose address and outputs repeat an earlier one counts `repeated`. Past the
   item's limit of distinct matches, a new one is `capped`.

A `range` check abstains, counted `range_unchecked`, unless the reference names the
item's own container and the caller knows that container's highest number: Loom cannot
know another container's numbers, and refusing them would drop every cross-container
reference.

The negation window ends at the reference and starts at its line or `window_chars`
back (24 by default). A term matches as a whole word, so `cannot` and `notably` hold no
`not`, also where the window starts inside the word, and neither does `notABC-1`, where
the reference starts inside it. A negative pattern is searched as in the whole text:
where its reach cuts a line, `^`, `$` and `\b` see the characters past the cut, and `^`
matches at a line start only under `(?m)`.

### Drop reasons

| Counter              | Meaning                                                                            | Counts as a drop |
| -------------------- | ---------------------------------------------------------------------------------- | ---------------- |
| `matched`            | A distinct accepted match                                                          | no               |
| `repeated`           | A repeat of an accepted match                                                      | no               |
| `range_unchecked`    | An accepted match whose range check abstained                                      | no               |
| `excluded_*`         | Text the rule is set to skip: code, comments, quotes, negations, negative patterns | no               |
| `excluded_saturated` | Text past the point a scan of a structure the rule excludes stopped at its bound   | no               |
| `too_long`           | A candidate longer than 2,048 characters                                           | yes              |
| `invalid`            | A validator refused the value, or a mention's or key's capture is empty            | yes              |
| `out_of_range`       | A number above the container's highest known number plus the margin                | yes              |
| `unknown_container`  | A placeholder with no capture and no container field                               | yes              |
| `template_invalid`   | A value the address cannot hold, or an address past the bound                      | yes              |
| `capped`             | A distinct match past the item's limit                                             | yes              |

`MatchResult.dropped` sums the drops; `sample` keeps the first 20 candidates that were
not accepted, for a preview.

### Structure scans

`prepare` reads each structure on first use and keeps it for every rule of the item.
Code and HTML comments are read in one pass, whichever opens first: a fence or a
backtick inside a comment hides nothing, and a `<!--` inside code opens no comment. Fences
are read as CommonMark reads them, so in ` ```\nFixes #1\n``` x\nFixes #2 ` both
references are hidden.

- Fenced blocks: a fence of three or more backticks or tildes opens a block, and a line
  of the same character, at least as long, with nothing after it, closes it
  (`server/knowledge/domain/section_split.py`). A backtick fence with a backtick after
  it on its line opens none: ` ```a``` b ` holds a code span. An unclosed fence runs to
  the end of the text.
- Inline code: a backtick span on one line.
- HTML comments: from a `<!--` to what ends it, as HTML ends it
  (`server/core/html_comments.py`). A `<!--` that nothing ends hides nothing, as for
  every Loom reader of such text.
- Quotes: lines starting with `>`.
- Sections (`section_spans`): an ATX heading's body runs to the next heading of the same
  or a higher level, an empty one such as `##` included, though it names no section. A
  heading inside a fenced block is none, and a closing `#` run counts only after a
  blank, so `## Using C#` is the section `Using C#`. The caller
  passes a section's span as the match context's `within`.

The code and comment pass and the quote scan each read at most 10,000 matches. Past
that point the structure is unknown: a candidate there of a rule that excludes that
structure (`fenced_code` or `html_comments` for the pass, `quotes` for the scan) is
`excluded_saturated`, and a rule that excludes neither reads on. Code and comments share
the bound because each decides where the other opens.

### Linear time

RE2 runs in time linear in the input for any pattern, so no rule can backtrack. The
constant depends on the pattern. RE2 searches with a DFA it builds as it reads, within
the pattern's 8 MiB memory bound, at a few steps per character. Where the DFA outgrows
that bound, RE2 falls back to its NFA, which reads up to the whole program at each
character: still linear, but slower by up to the program's size. Counted repetitions
of one class in a row (`[a-z]{1,600}[a-z]{1,600}` over a run of letters) do this and
take seconds on 1 MiB. A pattern whose DFA needs a state for each run of the last 21
characters (`a[ab]{20}X` over random `a` and `b`) does it too, at a cost its short
program keeps under a second. These bounds keep the constant small:

- A rule's pattern, its negation window, each of its negative patterns and their
  alternation compile to at most 4,096 instructions, which bounds the NFA's cost per
  character. The negation window's two word-boundary classes take about 2,700 of them,
  which leaves its terms about 1,400.
- Candidates are found by the pattern with its groups made non-capturing, which RE2
  runs by its DFA alone; a capturing group would make it read the whole match again.
- Groups are read only over a candidate of at most 2,048 characters, at a cost of the
  candidate's length times the program.
- Each item has a scan budget of `max(2 × limit, 2,000)` candidates
  (`Budget.for_item`), shared by its rules; every window search reads a bounded slice,
  so a text of one long line costs no more.

`tests/unit/test_reference_rules_linear.py` runs every shipped rule, every profile
sample's rules, four backtracking-prone patterns, counted repetition near the program
bound, `a[ab]{20}` (which matches random `a` and `b` every 22 characters or so, so the
scan budget stops it) and a rule whose 16 negative patterns and negation window sit at
their bounds over 1 MiB adversarial inputs, and each pair finishes within 100 ms of CPU
time on the machine the bound was set on. A slower or loaded runner scales the bound by
its own time for a fixed scan written without reference rules, so the check judges the
rule, not the runner. That bound is measured for those rules: a rule whose DFA falls
back, as above, takes longer, and the test checks that `a[ab]{20}X` grows linearly with
its input.

`match` bounds the candidates a scan reads, not its time, and each RE2 search is one
native call that Python cannot interrupt: a thread left running past a timeout keeps
spending CPU. A consumer that runs rules it does not ship over many items must bound
each item's scan in one of two ways: run the scans in a separate process it kills at
the bound, or cap the text a scan reads (a rule within every compile bound took about
14 s per MiB, so a bound of 100 ms admits about 7 KiB of such text). It treats a scan
stopped at the bound, or the text past the cap, as `saturated`: the references past
that point are unknown, not absent, so it removes no link the item held.

`match` caps the text when the caller passes it `Reads`, the characters the scans that
share it may read of one item: the text each searches and each candidate's negation
window and negative-pattern window, paid in text order as the scan reads them, the text
up to a candidate, then its windows. Before each search the scan's stop moves back to
where the characters left run out, at the last blank, line end or list separator
(ASCII or CJK) before that point, so the characters read never pass the reads; a scan
also stops at a window it cannot pay for. A text with no such place within the reads
stops where they run out, inside a word: RE2 reads the text past a stop as context, so
a pattern that ends at `\b` finds no reference cut there, and a match that reaches such
a stop is not read, since the reference may run on past it. So a long item's first
references are read with their windows, and the references past the stop are unknown.
The places a stop may fall are found once a scan, and each move is a binary search; a
scan of one section of a long item converts its offsets to UTF-8 from the nearest
offset an earlier scan of that item converted, so the sections of an item cost its
length once, whatever the rules. The sync's
[reference extractors](#reference-extractors) pass one per item, of 8,192 characters
(`extraction.DEPLOYMENT_SCAN_CHARS`, about 110 ms at that rate), shared by the rules a
deployment wrote, each of which pays for the title and body it scans, so only the first
of them in profile order read a long item whole: at most two read an item of 4,096
characters whole, and past 8,192 the first is cut short and the later ones read little
or nothing. An extractor whose scan stops short reads nothing more of the item, and one
left no reads runs no scan, so an item of many sections costs scans up to the reads,
not one a section and rule. Each extractor whose scan of an item stops short is
counted under it (`read_in_part`). Loom's shipped rules are measured above and read
each item whole. A dry run reads at most 200 items, so its rules of a deployment read
at most 1.6 MiB, about 22 s at that rate, within the update op's 60 s budget. The
extractors run in the derive's worker thread however short the wave's text, so no rule
holds the event loop.

### Shipped rules

Loom's defaults ship as data in `server/knowledge/domain/reference_rules_defaults.json`,
loaded by `default_rules()` and `default_rule(id)` through the same model:

| Rule                 | Matches                                                                                             | Address                                   | Relation     |
| -------------------- | --------------------------------------------------------------------------------------------------- | ----------------------------------------- | ------------ |
| `closing_references` | `closes`, `fixes` or `resolves` and an issue (`#12`, `owner/repo#12` or its URL), starting its line | `github://{owner}/{repo}/issues/{number}` | `fixes`      |
| `url_references`     | An issue URL                                                                                        | `github://{owner}/{repo}/issues/{number}` | `references` |
| `commit_references`  | A full 40-character commit hash, bare, as `owner/repo@hash` or as its URL                           | `github://{owner}/{repo}/commit/{sha}`    | `references` |

`closing_references` skips code, HTML comments and quotes, and its negation window
holds `not`, `never`, `no longer` and the negative contractions, so `does not close #12`
links nothing even in a copy of the rule without line anchoring. `fixture #12` names no
keyword. A short commit hash names no stored address, so only full hashes match.

## Relation registry

A link names a relation, such as `fixes` or `references`. The registry says what each
relation means in a namespace: its inverse, the direction it is stored in, how much a
link under it is trusted, which items and entities each end may be, the attributes a
link carries and the upstream spellings stored under its name. It lives in the
namespace's `relation_verb` entries in `loom.namespace_ontology`, over a seed vocabulary
Loom ships. The registry is pure code over those rows: `server/identity/domain/relations.py`
checks a registration and turns a stated link into its stored form, and
`server/identity/app/namespace_ontology.py` reads and writes the rows. Memory verbs, the
relation words extraction is offered for a fact's triples, are `relation_verb` entries
too. Their aliases count for declared cardinality, for a closure, for the ontology
notes a memory write answers and for the names the facts reads serve, and a fact a write
states under an alias is stored under the verb's own form. A verb's inverse is read the
other way round: a closure over it walks the verb's facts the other way, and the facts
reads serve a fact stated under it under the verb's name with its ends swapped
([relation names](../features/entity-graph.md#relation-names)). The other relation fields
apply to links only.

### Fields

`namespace.register_ontology` takes seven relation fields on a `relation_verb` entry; any
of them on another kind is refused (`relation_fields_on_kind`), except an entity type's
`aliases`, which are other names of the type
([team vocabulary](../features/team-vocabulary.md)). A field left out keeps its stored
value, so a call that sets the status alone (accepting or retiring an entry) keeps the
rest.

`transitive` is a memory verb's field like `cardinality`, outside the seven: setting it
does not give an entry relation fields (`has_relation_fields`), so an entry of a seed
name that sets only `transitive` still takes the seed's relation fields and keeps its
own flag (`inherited`). The ontology cache reads it into its relation map, which a
closure resolves its relation through ([team vocabulary internals](team-vocabulary.md)).

| Field             | Holds                                                                                                                           |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `inverse`         | The relation's name read from the other end (`fixed_by` for `fixes`); "" for none                                               |
| `direction`       | `<from type>-><to type>`, the order a link is stored in, each end within `from_types` and `to_types`; "" keeps a link as stated |
| `authority_class` | `strong` (a declared link is strong), `lead` (every link is a lead) or "" (the source's trust policy decides)                   |
| `from_types`      | The endpoint types the link's source may be, up to 16; empty allows any                                                         |
| `to_types`        | The endpoint types its target may be, up to 16; empty allows any                                                                |
| `attributes`      | Typed attributes a link carries: `name`, `type`, `enum` (an enum's values, up to 32 of 1 to 64 characters) and `required`       |
| `aliases`         | Upstream spellings stored under this name, up to 16                                                                             |

A name, an inverse, an alias and an attribute name are lower-case letters, digits and
underscores, starting with a letter, at most 64 characters (`relation_name`,
`relation_attribute`). An endpoint type is `item`, `item:<kind>`, `entity` or
`entity:<kind>` (`relation_endpoint`). An attribute's type is `keyword` (1 to 512
characters), `enum`, `number`, `datetime`, `boolean` or `address` (1 to 2,048
characters); only an enum lists values. A call that sends `attributes` lists at most
`knowledge_relation_attributes_max` (`relation_attributes_max`); one that leaves them out
keeps the stored list, so an entry stored with more before the limit was lowered can
still be retired, accepted or edited.

Spellings are matched case-folded, with spaces and hyphens read as underscores, so an
upstream `Fixed by` is `fixed_by`. Each spelling of a relation (its name, its inverse and
its aliases) belongs to one relation in a namespace: a registration that spells what
another relation of any status spells, a seed relation included, or that lists its own
inverse as an alias, is refused `relation_alias_conflict`, naming the other relation.

The name grammar and `relation_alias_conflict` apply only to an entry with relation
fields, its own or, for a seed name, the seed's it takes, so a memory verb may keep a name
outside that grammar. A memory verb, an entry with no relation fields, claims no spelling
in the relation map, which reads facts: its name reads as the verb only where no relation
with fields spells it. The stored-form check below covers memory verbs on both sides: a
memory verb's name is checked when it is saved, and a live memory verb's name keeps a
relation from a spelling stored in the same form.

Facts store a verb in the form the namespace's relation map gives it, so each stored
form belongs to one verb. A registration of a spelling, a name, an alias or an inverse,
that another accepted or pending relation of the namespace stores (a memory verb's name
included) is refused `relation_spelling_taken`, naming that relation and the role the
spelling has there; one stored as one character or none is refused
`relation_name_unstorable`, which suggests `instance_of` or `kind_of` for a spelling that
starts with a form of "be", as `is_a`. A spelling the stored entry already has is not
checked again, and a retire checks nothing, so a collision stored before the check blocks
no edit. A live memory verb `fixed_by` keeps `fixes` from storing `fixed_by` as its
inverse until it is retired: an override that names it, and a first save of `fixes` that
does not send `inverse`, such as one that sends only a description or only aliases, which
takes the seed's inverse. A refusal over a spelling the save takes from the seed, in a
field it does not send, says the spelling comes from the seed and names both ways out,
retiring `fixed_by` or giving `fixes` an inverse of its own; a spelling the save sends is
refused as its own, even when it equals the seed's. A seed relation whose inverse is its
only relation field, as `caused_by`, follows the seed again when saved with an empty
inverse and no other relation field, so its refusal asks for another inverse unless
another relation field is set.

```bash
loom call namespace.register_ontology --data @relation.json
```

```json
{
  "kind": "relation_verb",
  "name": "fixes",
  "inverse": "fixed_by",
  "from_types": ["item:change"],
  "to_types": ["item:issue"],
  "direction": "item:change->item:issue",
  "aliases": ["resolves", "closes"]
}
```

### Seed vocabulary

Every namespace starts from the relations in `server/identity/domain/relation_seed.py`.
`namespace.list_ontology` lists them with `origin: seed`, and the namespace's own entries
with `origin: namespace`; its `origin` input lists one of the two.

| Relation       | Inverse         | From types | To types       | Notes                                 |
| -------------- | --------------- | ---------- | -------------- | ------------------------------------- |
| `references`   | `referenced_by` | item       | any            | alias `related_to`                    |
| `duplicate_of` | `duplicated_by` | item       | item           |                                       |
| `parent_of`    | `child_of`      | item       | item           |                                       |
| `blocks`       | `blocked_by`    | item       | item           |                                       |
| `fixes`        | `fixed_by`      | item       | item           |                                       |
| `reverts`      | `reverted_by`   | item       | item           |                                       |
| `backport_of`  | `backported_as` | item       | item           | alias `backports`                     |
| `caused_by`    | `causes`        | any        | any            |                                       |
| `mentions`     | `mentioned_by`  | item       | item or entity | authority `lead`: a mention is a lead |
| `member_of`    | `has_member`    | any        | any            | attributes `status`, family `field.*` |
| `moved_to`     | `moved_from`    | item       | item           |                                       |
| `decided_in`   | `decided_from`  | item       | decision       | reserved; direction item to decision  |
| `supersedes`   | `superseded_by` | decision   | decision       | reserved                              |
| `restates`     | `restated_by`   | decision   | decision       | reserved                              |
| `revises`      | `revised_by`    | decision   | decision       | reserved                              |

A decision end is `item:decision`, a decision address
([decision addresses](#decision-addresses-and-lineage-links)). Only `decided_in` states a
direction, and no seed relation states a cardinality. `member_of` alone states
attributes: `status` and the family `field.*`, whose members `field.<id>` a link carries
any number of, each a `keyword`, up to `knowledge_relation_attributes_max` attributes in
all (`attributes_max`). A board listing writes them (`github` sources' boards, in
[knowledge](../features/knowledge.md#boards)). A family is the seed's alone: a namespace
entry of `member_of` with every relation field at its default inherits the seed's
attributes, one that declares attributes of its own is served as registered and may list
`field.*` among them, and any other registration of a name ending `.*` is refused
`relation_attribute`.

The last four are the decision relations, of authority class `strong`. Only decision
lineage writes links under them, and a namespace cannot take their names over:

- a registration that gives one of the names relation fields or a derived rule is refused
  `relation_reserved`, unless the row stays hidden; a memory verb of the name registers
  as any memory verb does, and links still read the seed entry; a namespace never hides
  one ([team vocabulary](team-vocabulary.md#seed-relations));
- a link under any of their spellings, from a declaration, a profile field rule, an
  extractor output, a block field or a finding schema's `link`, is refused
  `relation_reserved`, and a source profile or a schema that names one is refused at its
  write;
- the index keeps the seed entry over any namespace row of the name, and leaves out a
  namespace relation named as one of their names or inverses with every spelling it
  lists; a namespace relation that lists one of their spellings as its inverse or an
  alias is served without that spelling, so a link to it reads under its own name. The
  server log warns of a relation left out and of a spelling lost;
- a read serves a row under one of their names or inverses only when the lineage
  asserter wrote it.

`namespace.list_ontology` answers the four with `reserved: true`. A namespace row of one
of their names is listed in the seed entry's place, with `origin: seed`, the seed's
relation fields, which links read, and the row's status, memory-facts use and `sha256`,
so a change sent back over it names the row it changes; the register answers the row as
stored. `shadowed: true` marks a live namespace relation, one with relation fields or a
derived rule, that shares a spelling with a decision relation: on a seed entry, the
namespace's row of its name; on a namespace entry, a relation named as one of their
inverses, or one that lists one of their spellings as its inverse or an alias. A plain
memory verb of one of the names is the memory plane's alone and is not shadowed.

A namespace that registered one of the four names, or one of their inverses, as a
relation or a memory verb under a build that allowed it loses that name for links: its
stored links are no longer served, the next derive of each item tombstones them, and a
profile or a schema that still names it is refused until it names another relation. A
relation also loses every other spelling it lists. The way out is to register the
relation under another name, point the profiles and schemas at it (a profile change
derives the stored items again, so the links come back under the new name), and take the
old relation out: for a decision relation's name, with **Drop this namespace's copy** on
its row (`namespace.set_inherited_ontology` with `follow`), which drops its relation
fields; for an inverse, with the row's **Retire**. A relation that lists one of their
spellings as its inverse or an alias keeps its name and loses that spelling: an edit
gives it another, since an edit that keeps it is refused `relation_alias_conflict`. A
retire of a relation named as one of their inverses, or of one that lists one of their
spellings as its inverse or an alias, is a registration with status `tombstoned`, which
keeps the stored fields and is never refused for that spelling; a register that sends
`tombstoned` for one of the four names is refused `inherited_term`, since a namespace
never hides one.

A namespace entry of a seed name replaces the seed entry, and its spellings shadow the
seed's. An entry of a seed name whose seven relation fields are all at their defaults,
such as a memory verb registered under that name, takes the seed's relation fields and
keeps its own status, description and cardinality. The first call that sets a relation
field on a seed name starts from the seed's fields, so setting `aliases` alone keeps the
seed's inverse and types. To follow the seed again, register the seven fields at their
defaults.

A spelling two namespace entries with relation fields claim, which two registrations
racing can store, is dropped from the namespace's index with a warning in the server
log: a link under it is refused until an admin changes one of the entries. A row this
build cannot parse, such as one a later build stored, is left out of the index with a
warning, and so is every spelling it may hold: its name and, for a seed name, each of the
seed entry's spellings, so a link under them is refused rather than read with the seed's
fields. The list serves the row with its stored aliases and its other relation fields
empty; the `names` filter and a register's name check compare those aliases, and a
registration of its name must send all seven fields (`relation_unreadable`).

### Links under the registry

These are pure functions over the namespace's index (`load_relations`). The link writer
runs every stated link through them before it stores one
([writing links](#writing-links)).

`normalise` turns a stated link into its stored form. A spelling the index does not hold,
or a pending relation, is refused `relation_unknown`; a retired one, `relation_retired`;
a derived rule's name, `derived_relation`, since a rule's links are computed at read
([derived rules](#derived-rules)). A decision relation is refused `relation_reserved`
unless decision lineage writes it (`lineage`, [seed vocabulary](#seed-vocabulary)).
An inverse spelling swaps the ends and stores the link under the relation's name, as
does a forward spelling whose ends fit the relation's direction only the other way
round. A link from an address to itself is refused `self_link`, and an end outside the
relation's types `endpoint_type`. An end whose item kind is unknown passes a list that
names any item kind; an entity end never passes an item-only list. An `entity:<type>` end
passes a list naming a type above it, at most three levels up (`RelationIndex.subtypes`,
from the namespace's [parent types](team-vocabulary.md#parent-types)), so a relation from
`entity:service` takes a link from an `entity:microservice` once that type is a kind of
`service`. Both tokens find their type by `key_text` of its name and aliases, as the
type tree resolves a spelling, so `entity:sales_order` names a type `Sales Order`. An end
of the listed type itself passes only as listed, whether or not that type has a subtype.

`check_attributes` reads a link's attributes as canonical text by their declared types
(`attribute_unknown`, `attribute_type`, `attribute_missing`, and `attributes_max` for a
relation that declares a family, past `knowledge_relation_attributes_max` attributes,
its members counted): a number without a fractional part as an integer, a datetime as
UTC to the millisecond (`2026-01-02T03:04:05.000Z`), a boolean as `true` or `false`.
`settle_authority` gives a link's authority: a lead under a `lead` ceiling or a `lead`
relation; strong when the source's trust policy matched, or for a declared link of a
`strong` relation; a lead otherwise.

The tracker reads its `edges` rows through the same index. A reader asks for relation
names and matches each one's name and aliases, a retired relation's included, so its
stored edges stay served; every edge answers its relation's name. It compares the stored
`rel_type` with those spellings exactly, with no case folding, so a view writes them as
registered: lower-case, with underscores. Rows of one relation between the same two items
are one link, and a reader's row limit counts links. Accepted and retired relations are
served, a pending one, a memory verb or a decision relation never; an inverse spelling, or
one no served relation maps, is not served
([record contract](../features/tracker/record-contract.md#required-tables)). A decision
relation's spelling maps to none, even one a namespace relation lists, since an edge row
is not decision lineage.

### Limits, audit and upgrades

A namespace holds at most `knowledge_relations_max` live `relation_verb` entries, memory
verbs included; an edit or a retirement of a live entry is always allowed
(`relations_max`). Registering an entry takes the `admin` role on the namespace.

`namespace.register_ontology` answers the entry before and after the call (`previous`
and `entry`; `previous` is the seed entry for a seed name the namespace never
registered). The audit row of the call records both with the description as its SHA-256
and length, and the attributes as their shape and a SHA-256, because `loom.audit_log`
outlives an erasure; it never records the description's text or a writer's name.

The relation fields are columns that migration 283 adds. A call that sends one is
refused `rollout_incomplete` (503, retryable) until every live replica runs that
migration, so a build a release behind never writes the entry without them. Such a build
ignores the fields and names them in `ignored_args`. After a rollback, a registration by
the earlier build writes the entry's relation fields back to their defaults
([rolling upgrades](rolling-upgrades.md)).

## Tables and keys

Every row of these tables is derived from one item, its owner. Migration 317 creates the
link tables, whose rows carry the identity tuple of their writer; the link writer stores
rows once every live replica runs migration 324 ([rolling upgrade](#rolling-upgrade)).
Migration 381 creates `link_target_checks`, whose rows the `link_target_check` worker
writes with the identity tuple of each link it checks.

| Table                  | One row per                                                                                 | Written by                     |
| ---------------------- | ------------------------------------------------------------------------------------------- | ------------------------------ |
| `item_links`           | link an owner asserts: `(namespace, owner_uri, asserter, relation, to_key, from_key)`       | the link writer                |
| `item_link_ends`       | end of a link: an `out` row at its from-key, an `in` row at its to-key                      | `item_link_ends_mv`            |
| `address_aliases`      | alias an owner asserts, keyed by the alias's address key                                    | the link writer                |
| `address_alias_owners` | the same alias, keyed by its owner                                                          | `address_alias_owners_mv`      |
| `document_facets`      | typed field value of an item, keyed by field and value                                      | the link writer                |
| `document_facet_items` | the same value, keyed by item                                                               | `document_facet_items_mv`      |
| `item_derivations`     | item: the revision, digests and counts of its last derivation                               | the link writer                |
| `link_audit_labels`    | audit sample of a source's reference extractor, and its label                               | `knowledge.links.audit`        |
| `link_target_checks`   | link a source's item asserts: whether its target resolves ([target checks](#target-checks)) | the `link_target_check` worker |

`server/knowledge/store/item_links.py` builds the rows of `item_links` (`link_row`),
`address_aliases` (`alias_row`) and `item_derivations` (`derivation_row`), and holds the
link writer's statements; `server/knowledge/store/document_facets.py` builds and reads
the facet rows.

A link is `(relation, from, to, basis, authority, asserter)`. The asserter names who
states it: a declared field (`field:<name>`), the item's text (`stated:text`), a source's
reference extractor (`extractor:<source key>/<id>@<version>`) or machine block
(`block:<source key>/<id>@<version>`), a source's listing of a board
(`board:<source>/<owner>/<number>`), a person (`person:<folded principal>`), an agent
(`agent:<actor>`) or a decision's lineage (`lineage:decision`). The source key is the
source's name for a namespace source and its id for a mirrored one. A writer owns a class
of asserters: an entry ending in `:`, `/` or `@` owns every asserter it starts, any other
entry exactly one, so `board:o/7` never owns `board:o/70` (`owns`).

A version is nanoseconds and a removal is a tombstone row (`removed = 1`) of the same
key, so every version of a key shares the key's columns. Each table is a
`ReplacingMergeTree(version)` with no partition key, no TTL and no projection: an
erasure deletes their rows with a lightweight delete, which a projection would refuse.
A view carries no delete, so every delete reaches both tables of a pair, the
owner-keyed one (`item_links`, `address_alias_owners`, `document_facet_items`) last,
from one key list read from both. A link's `owner_uri` is the stored address of the
owner, a mirrored copy's `#<source id>` suffix kept, so a copy's links are its own; its
two addresses are canonical, with no suffix. `link_row` refuses an end address that is
not canonical (`address_not_canonical`), and so does `alias_row` for an alias's target,
except an item's own `lookup_form` alias, whose target is the item's stored address.

## Addresses

`server/knowledge/domain/addresses.py` holds the canonical form of an address and its
key. The canonical form changes a stored address only where two spellings name one
thing:

- the address is trimmed, and refused when empty, over 2,048 characters, or holding a
  control character (`address_invalid`);
- a mirrored copy's `#<source id>` suffix goes: a link names the item, never the copy;
  every such suffix at the end goes, with the blanks before it;
- an `http` or `https` address loses its fragment and has its scheme and host
  lower-cased; its user info, path and query are kept byte for byte, with no parse and
  rebuild;
- an entity address is `entity:<kind>/<key>`: the kind lower-case letters, digits and
  underscores; the key's case kept but for a person's, which is case-folded as a
  principal is (`person_address`), and then at most 512 characters, with no leading `/`
  and no mirror suffix, so an entity address is its own canonical form;
- any other address is kept as stored, a `?` or `#` in it too.

Each cut trims what it leaves, so a canonical address is its own canonical form and has
the key of every spelling of it.

An entity key holding a contact, such as an email address, is refused
(`contact_in_clear`): no entity address holds a contact in clear. The contact rule is
`server/core/keyed_hash.py`'s, which the person keep-out list of erasure reads too.

The key of an address is the first 8 bytes of `sha256(org \0 canonical address)`,
big-endian, and never 0 (a 0 becomes 1). It carries no namespace, since an address names
none: a link resolves to whichever namespace holds the item. `strip_mirror` gives the
item a stored address names, by the ownership tag of its copy.

### Decision addresses and lineage links

A decision is addressed as `decision:<namespace>/<memory key>`, and one of its versions
as `decision:<namespace>/<memory key>/<version>` (`decision_address`). Each part is
percent-encoded with nothing left safe, so a `/`, `?`, `#` or `%` in a key stays inside
its part and an address has one spelling: `parse_decision_address` answers the parts only
for that spelling, and None for one or more than three parts, an empty part, a
lower-case escape or another scheme. The namespace is the one the decision is read under,
a collection and never its mirror. An endpoint of such an address is `item:decision`.

`assert_lineage_links` in `server/knowledge/app/item_links_write.py` writes a decision's
lineage: `decided_in` from each source item to the decision, `supersedes` from a version
to the version it replaced, and `restates` or `revises` from the decision to an earlier
decision of another scope. It replaces the decision's whole set of lineage links as any
writer replaces its class, each row `declared` and settled strong by the class (rule
`relation:<name>`), asserted by `lineage:decision` and owned by the decision address. A
set that does not fit its decision (`check_lineage`) raises ValueError, a caller's bug.
With `erase`, every version of each lineage key the decision holds that the write does not
keep (outside the set, or dropped from it by the checks or the item cap), whether this
call or an earlier one tombstoned it, is deleted with lightweight deletes, the end rows
first. The deletes run inside the governance path `store.derived` ([governance
journal](../reference/governance-journal.md)), since they finish replacing the decision's
set; the reads that choose those keys are decision reads, and `[]` with `erase` leaves no
row the decision owns. No Loom path calls the writer: a test holds the list of modules
that may call it, which is empty, and checks that only the link writer passes `lineage` to
`normalise` or `plan`.

## Writing links

`server/knowledge/app/item_links_write.py` writes the rows. An item owns its links and
aliases, and a write states the whole set that one writer's asserter classes hold for
the item (`plan`, then `diff` and `alias_diff`):

- a row the set holds unchanged is not written;
- a new row, or one whose relation fields, attributes, validity or authority changed, is
  written at a new version;
- a live row of the writer's classes that the set no longer holds is tombstoned, with a
  copy of its columns.

A row of another class is never touched, so a link a person declared outlives a sync of
the item's text. A new version is `max(now, previous version + 1)` in nanoseconds, so a
write lands above the row it replaces whatever the replicas' clocks say.

Each stated link passes the namespace's registry before it is stored: its addresses lose
their signature parameters (`strip_link_signature`), then `normalise`,
`check_attributes`, the validity and `settle_authority` run, and a refused link is
counted, never stored. An item holds at most `LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX` live
links over all its asserters: a write gets the room the other classes leave, keeps its
strong links first, and counts the rest as capped.

| Writer           | Owns                                                                   | Runs                                                                |
| ---------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------- |
| derive           | the source classes its contributors write, and the item's lookup alias | after each wave of document writes, inside the claim the wave holds |
| unsourced        | every source class (`field:`, `stated:`, `extractor:`, `block:`)       | for a written document no source sync wrote: it loses them all      |
| retraction       | every class but decision lineage, and every alias                      | when a document is deleted or retired                               |
| a board listing  | its own board's rows (`board:<source>/<owner>/<number>`)               | a `github` source's sync turn, with `assert_batch`                  |
| a declarer       | its own class (`person:`, `agent:`)                                    | `assert_links`, `assert_exact`, `assert_aliases`; agent findings    |
| decision lineage | a decision's lineage (`lineage:decision`)                              | `assert_lineage_links`, which no Loom path calls                    |

`assert_exact` is the single-key form beside `assert_links`: it writes the assertions it
is given and tombstones the owned keys it names, touching no other row of the owner, so
one person's assertion is written or retracted beside another person's of the same
class. Each assertion passes the registry as above; the per-item cap does not apply. An
agent's finding, a record of a schema that declares `link`
([findings as links](../features/memory/writing.md#findings-as-links)), is owned by its
record's address, `record:<namespace>/<schema>/<key>`. A record write asserts the agent's
link with `assert_links` over the `agent:` class and retracts with `assert_exact` the
confirmations of a link it moved or of another user's record; `knowledge.links.confirm`
writes one person's decided assertion with `assert_exact`. Both hold one lease per
finding and read the record's head under it (`server/knowledge/app/findings.py`). A
write whose record is no longer the key's newest active one asserts nothing: a later
write of the key links it, and a record erased or retired since needs no link.

A derive reads each written source item's stored row, never a fetch: its contributors
(`Contributor`) read the text an agent's read serves of it, tags and fields with the
source's profile, and run off the event loop for a wave over 16,384 characters
(`anchoring.off_loop`) or whose items run extractors. Three are registered: field rules
(`field:` asserters) and URLs in the text (`stated:`), both of the `links` class, as
[profiles and trust](#profiles-and-trust) says, and the profile's reference extractors
(`extractor:`, the `extractors` class), as [reference extractors](#reference-extractors)
says. The text is `item_links_write.served_text`: the stored text without the
[hidden passages](living-documents.md#hidden-text) a read leaves out, a passage a person
shows to agents and a hidden slide or sheet kept. So no link, mention or facet value
comes from a passage an agent does not read, and a match across the place one was cut
reads as an agent reads the text there. Machine blocks are read over the stored text
instead, which keeps a block written as an HTML comment though no read serves it, unless
a passage hidden for another reason holds it
([machine blocks](#machine-blocks-and-boilerplate)). A person's choice of passages to
show is a write of the item, whose derive reads the text it now serves. A derive also
writes the item's lookup alias and its derivation record. The lookup alias maps the
canonical form of the item's address to its stored address, so a link that names the
canonical form finds a mirrored copy. A derive never fails the document write it
follows: a failed wave is logged and counted (`loom.links.derive_deferred`), and its
items' records read `pending`. The next sync turn the server runs for the source that
wrote an item takes its `pending` record up again (`catch_up`, below): it derives a live
item from its stored row, as a read serves it, and retracts a deleted one by its record.
A source assigned to a worker subject has no such turn, since its turns run through the
worker's ops (`source_worker_turns`). Its live item is derived again at its next write,
and a deleted one keeps its rows until its address is written again or purged. A
document no source wrote gets its lookup alias and record at its next write or from the
re-derivation's alias pass
([re-deriving after a profile change](#re-deriving-after-a-profile-change)), which also
retracts one deleted in a failed wave by its `pending` record; a deleted document whose
`pending` mark failed too keeps its rows until its address is written again or purged.

A written document that no source sync wrote takes the unsourced route: it owns its
lookup alias and loses every link and alias a derive wrote. When it has a derivation
record, because a person's edit took it from the sync or a failed wave left it
`pending`, the record is written again `current` under no source name, so a later
removal of the source does not select the item and leaves its lookup alias and moved
aliases live. A document with no record gets none.

Each write takes its statements in this order: a `pending` derivation record for every
item whose rows change, the link rows, the alias rows, then the items' final records
(`current`, or `retracted` after a retraction), versioned when they are written, so,
while the replicas' clocks agree, a record a source's removal wrote meanwhile does not
hide them. A statement holds whole items, new versions before tombstones, and at most
100,000 rows and 64 MiB. A write cut between two statements leaves its records `pending`,
so the next write states the item's whole set again; a reader in between sees more links
than the item states, never fewer.

A source's removal retracts what the source's items own before the removal is recorded
(`retract_source`), over the items whose derivation record the source wrote and that is
`pending` or `current`. One `INSERT … SELECT` marks their `current` records `pending`.
Then, a page of items at a time in address order, four more tombstone each live link of
the source classes and of the source's own board listings (`board:<source>/`, which a
source name, holding no `/`, keeps apart from another source's), then each alias, then
each facet value, then mark the page's records still `pending` `retracted`. Each
statement of a page reads only the page's range of addresses and its items' rows. A page
holds as many items as three million rows of one statement allow (`RETRACT_PAGE_ROWS`):
a link's tombstone and its two end rows, a facet value's tombstone and its item-keyed
copy. The first page of an attempt counts each item at the per-item cap's upper bound,
20,000 links, since lowering the cap keeps the links an unchanged item holds
(`first_page`), so it fits the tightest bound a statement of it runs under: the
per-statement bound of the turn lease or claim it runs in (`leases.statement_bound`: 9 s
under a 60 s document claim or sources lease, 18 s under the two-minute turn lease), or
the statement deadline (`LOOM_CH_TIMEOUT_WRITE_S`) on a removal's own retraction. Each
next page counts each item at the rows per item of the page before's largest statement,
with at most four times its items and at most 50,000 (`next_page`), so items with many
facet values and few links do not grow a page past the bound. A dense run of items after
a sparse one can still meet a page too large and be cut. A failed statement leaves the
records of its page and of the pages after it `pending`. The retry starts at that page
with a first page again and keeps what the failed attempt finished, so retries converge,
and a removal that already ran writes no row. While the source stays, its syncs derive
the items left again as they do a failed wave's. A record a wave wrote `current` while a
page's statements ran stays `current`, since the wave's rows may have landed after the
tombstones read, so the next pass selects it. The statements go with no deduplication
token, and each selects again what is left. The link statement also writes again every
tombstone at or past its item's `pending` record. A cut attempt on the same page wrote
such a tombstone, or a wave since the record was marked, such as a derive that failed
after its link statement. Writing it again writes the end rows of one whose view block
was lost, and only the cut page's tombstones go again. The alias statement reads the
view's target, where such a tombstone still reads live. These statements and a
deletion's reads of the rows it tombstones are decision statements: they run with the
query condition cache off, and each forms its parts at about 100,000 rows rather than
the server's million, which bounds its memory. When a statement fails in a way a retry
may pass (the store down or giving no answer, busy or past the deadline, or in a state
of ClickHouse's own that clears by itself), the removal is refused
(`BACKEND_UNAVAILABLE`, 503, retryable) and the source stays. Any other error, such as a
statement ClickHouse refuses, raises as it is.

The retraction runs before the removal takes the namespace's sources lease, whose bound
on one write a large source's retraction outlasts. A removal refused or failed after it,
for a busy lease among others, marks the source's `current` records `pending` again
(`mark_source_pending`). A wave that read its rows before the retraction and wrote its
record after it holds a `current` record over tombstoned rows, and the mark leaves it to
the next sync turns the server runs for the source, with the other items. Only a wave
whose record lands after that mark leaves such an item `current` without its links,
until it changes upstream or the removal is retried. A second pass, the last step under
the lease, tombstones what a write racing the removal stored, and a wave that derives
after the removal reads the source retired and retracts the source's rows itself, as its
last step, once its other documents are written and its deleted ones retracted. Both
read every derivation record of the namespace, so each is cut within its lease or claim:
the second pass at nine tenths of what is left of the lease's block, a wave's at half of
what is left of its claim's. A cut pass ends as a failed one does and leaves the rest of
the block its time: the removal's is logged, and a wave's fails the wave as any of its
failed steps does. For a day after a removal, the governance pass retracts what the
removed source still holds ([below](#repairing-a-removed-sources-links)). A declarer's
links survive the removal; only their item's deletion removes them. A moved item's live
links and aliases are written again under its new address at new versions with their
`asserted_at` kept, before the old address's tombstone retracts them (`carry_on_move`); a
failed carry is logged and the move stands.

A sync turn of a `gdrive`, `notion` or `recording` source, unless the source is mirrored
or a worker source, reads the derivation records of the stored copies it compares
(`behind`). A copy whose record is missing or at another revision is behind, and so is
one whose record is not `current` or was derived under another profile digest
([profiles and trust](#profiles-and-trust)) unless it is set aside after a derive that
failed alone (below): when it is unchanged upstream, the turn derives it again from its
stored row once its listing ends (`catch_up`), 100 copies at a time under their
claims, with no fetch. The catch-up runs
after the turn's revalidation pass, on what the pass's bound leaves, so it never takes
the bound from the source's own freshness, and it derives at most 2,000 copies a turn,
so one source's backlog is bounded per turn. A wave whose claims are busy, and every
copy past the turn's 2,000 or the pass's bound, waits for a later pass. In the waves the
copies behind leave of the turn's 20, the catch-up then takes up, in address order, the
items whose record the source wrote that read `pending` (`pending_items`): a failed
wave's, and a deleted copy's, which no listing names. It reads them once the copies
behind are derived and only while the pass's bound has room, and a failed read leaves
those copies derived. The set index on `state` skips every granule that holds no
`pending` version, so the read costs the granules of those records and of the recent
writes, not the namespace's. Each wave derives the live items and retracts, by the row
before it, each one whose head was deleted or is absent. A wave that fails once its
heads are read marks its copies `pending`, as a failed document wave does. A failure no
retry would pass, such as a contributor's error on one item's text or a refused insert,
would fail the same way at every turn, so the wave is split in halves, each a wave of
its own run before the next wave, the first half first, until the copy that fails is
alone: seven splits of a whole wave at most, each running both halves, so up to 14 waves
after the whole one. That copy's `pending` record counts `failed_alone`, and for an hour
(`FAILED_RETRY_S`) neither `behind` at its revision nor `pending_items` takes it, so
later turns reach the items past it. A new revision of the item is behind at once, and
after the hour it is tried again, so a build that no longer fails on it derives it. The
halves count against the turn's 20 waves, so a failure on every item costs a turn no
more than its 20 waves, and a wave's copies that its halves did not reach in the turn
are counted deferred and taken up by the next turn. A turn that runs its waves thus
derives copies or sets one aside. A whole wave of 100 with one copy that always fails
takes 13 to 15 of the turn's 20 waves, so a backlog with such a copy in each wave sets
aside one or two of them a turn, deriving the other copies of their waves, and derives
the rest once they are set aside. Any other failure stops the turn's waves. A `slack` or
`linear` source, a mirrored source and a worker source mark no copy behind, so their
catch-up takes up only their `pending` records. A source assigned to a worker subject
runs no catch-up: its `pending` records wait for each item's next write.

Every write counts the rows it stored and tombstoned, the links refused as invalid (an
attribute, an address, the validity, or an asserter outside the writer's classes or of no
known kind), refused by the registry by reason, and cut at the cap. The metrics are
`loom.links.written` by relation and authority (a relation outside the seed vocabulary
counts as `other`) and `loom.links.refused` by reason. A sync turn sums its writes into
the source's sync state (`links_written`, `links_retracted`, `links_invalid`,
`links_capped`, `links_refused`), which `knowledge.source.list`,
`knowledge.source.inspect` and `loom knowledge source list` show, and the dashboard's
source page shows to the namespace's administrators. A mirrored, worker or connected
source's answer leaves its counts at their zero defaults (`sync_shown`), and the
dashboard shows no block for it.

### Repairing a removed source's links

For a day after a removal (`RETIRED_LINKS_FOR`), the source governance pass retracts what
a wave that raced the removal wrote under the removed source when the removal's last
retraction failed or was cut (`source_governance._retired_links`).

- **The mark.** Only a removal retracts a source's links, so the pass takes a retired
  source only while its sync state carries the mark `knowledge.source.remove` writes once
  the source's row is retired: the source's id and the removal's time. Every other
  retirement writes no mark and is left alone whatever its namespace reads now: a source
  retired with its namespace (deleted, erased, or its repository removed), a namespace
  registered again within the day included; one retired because its owner's authority is
  gone, whose links stay with its copies until each is deleted; and one whose connected
  account was disconnected.
- **Erasures.** A marked source whose namespace reads inactive, or that an open erasure
  may cover, is left to the namespace's collector or the erasure. The ledger is read again
  under the source's turn lease, which an erasure's first step (`retire_sources_of`) waits
  for.
- **Order and budget.** The pass runs first in its sources leg, within a tenth of the
  leg's time. It takes an org at a time: one keyed read of the removal marks of its
  sources retired in the last day in an active namespace (the `removal` member alone),
  then those not done, oldest removal first. A budget that ends in an org leaves the pass
  behind, and the next pass starts at that org, so every org is reached in turn. The place
  is a row of the worker's own in `loom.code_index_state` (org `''`), so a new leader,
  after a handover, a restart or a deploy, starts there too. It is not a key of the
  worker's pass cursor in `loom.worker_status`, since the release leg writes that cursor
  whole. It is read only when a source retired in the last day sits in an active
  namespace, and written only when it moves; a failed write is noted, and the next pass
  starts where this one did. One org's failed read is noted, and the pass goes on to the
  next org.
- **The retraction.** Each source is repaired under its turn lease, which every turn of
  the source holds, so no turn that raced the removal still writes, once the reads under
  the lease find no active source of the name, the mark still open, and no erasure opened
  since that may cover the namespace. The pass then probes the namespace's derivation
  records, filtered by the source, and when one of its items has a record that reads
  `pending` or `current` retracts the source, cut at the end of the tenth. With nothing of
  the tenth left after the reads it sends nothing, and the pass is behind. Every attempt
  keeps the pages it finished.
- **The lease's expiry.** Each statement of the retraction is bounded well inside the
  lease's two-minute TTL (`leases.statement_bound`), whatever the write timeout says. A
  cut or failed retraction leaves the mark open and lets the lease expire rather than
  release it, so a statement already sent ends before the lease does, and before an
  erasure's later deletes run.
- **Done.** Once the source holds nothing, the mark records the repair done (`done_at`)
  under the namespace's sources lease, waited for no longer than the tenth has left, and
  later passes skip it for the cost of its org's keyed read. A busy turn lease, a cut
  retraction, a sources lease too busy for the done write, or an org or source the pass
  did not reach marks the pass behind, and a later pass that day takes it up.
- **What holds.** Within the day, a removed source whose namespace stays active and that
  no erasure may cover holds no live link once a pass has finished it, and each removal
  costs one probe under its lease while nothing interrupts it. A source no pass finished
  within the day keeps what is left until each item is written again or purged. A
  mirrored source added again under its name gets a new id, and its row replaces the
  removed one's: the removed id's leftovers are not read again, and stay until each item
  is written again or purged.

## Profiles and trust

A source's profile (`server/knowledge/domain/source_profile.py`) drives the contributors
of the `links` class: `link_edges` (on by default) turns both off; `links` holds field
rules, each turning the values of one metadata field into links of a registered relation
to an item, an entity or a person; `person_edges` (off by default) lets a person rule
run; `trust` lists the origins whose links are strong. The guide is
[source profiles](../guides/source-profiles.md).

**Contributors.** `declared_links.declared` reads each field rule's values from the
stored metadata, at most 100 a rule (the rest counted `values_cut`), and asserts one
link a value under `field:<name>`, from the item to the value's address (`reverse`: the
other way). A value that is not text or an integer, names no valid address or holds a
contact, alone or in the rule's template, is counted (`field_value`, `address_invalid`,
`contact_dropped`), never asserted, whatever the rule's `to`, and so is a value whose
address is a person's while `person_edges` is off (`person_edges_off`), however the rule
or the value spells it. `declared_links.stated` asserts one `references` link under
`stated:text` to each absolute URL of the item's prose (fenced code and frontmatter
skipped), at most 500 (each address past them counted `urls_cut`): each address once
over the stored forms a person may paste of the same document (`document_addresses`),
none to the item's own address, and none to a URL that holds a contact in its user, path
or query, which is counted (`contact_dropped`, each address once, as `urls_cut`). A
closing punctuation or Markdown emphasis mark (`**`, `~~`) is not part of a URL. Both
test a field value or URL as it stands and percent-decoded once, since a query keeps its
bytes and an email in a query value is most often encoded (`ada%40example.com`). The
contact rule is broad on purpose, so a path that pins a version after an `@`
(`pkg@1.2.3`) is dropped as one. Neither writes a link end that holds a contact in
clear, and both read the stored row only. A worker's copy, at an assigned source's copy
address, derives with `link_edges` off while its source has no profile stored, since its
items are its worker's; once a namespace admin applies one, under that profile alone,
with no kind rule. Its row may declare its own links and facet values, which the put
keeps in the copy's metadata (`entry_links`, `entry_facets`): the `entry_links`
contributor states each link as a `declared` one from the copy, asserter `field:links`,
under the trust origin `entry` with field `links`, holding back a target that holds a
contact or, while `person_edges` is off, names a person, as for a field rule; the write
checks the rest against the registry. The facets contributor reads a declared field by
the facet rule whose id it names, through a `field` rule over the declared values, and
counts a field no rule's id names `facet:undeclared`, a value at a time. A copy takes a
profile change when it is next written: no backfill runs over an assigned source. The
profile takes no strip rule and no extractor with a key output
(`source_profile.validate_worker_rules`): the put stores the text and chunks it was
sent, so neither would run. A put binds `item_links_write.counts_into` around its
write, and its answer counts what the copy's derive did not store (held back, invalid,
refused and capped links, dropped and undeclared facet values); the worker sums the
answers into its turn's counts, which the source's sync block shows as a native source's
turn shows its `LinkTally`, since the derives of one turn run in many requests and no
process sees them all. The put and each batch also bind `source_profile.pass_profiles`
to a memo the turn keeps for 30 seconds (`source_worker_turns.turn_profiles`), so the
derives of a turn's copies read the source's profile once, not once a put.

**Kind rules.** A source kind may ship default rules (`KindSpec.default_profile`), which
a derive applies under the source's own (`source_profile.with_defaults`, never stored),
and its own derive (`KindSpec.derive_extra`), a contributor of the `links` class under
`field:` asserters that may also assert aliases. `kind_rules` builds that derive for the
source's applied profile on the event loop, before the wave's contributors run in a
worker thread, so what it reads past its input, a setting or a compiled pattern, is read
there, as the facet rules' patterns are. A digest comparison, such as the re-derivation
pass's or a dry run's of the stored profile, reads the applied profile alone
(`applied_profile`), which builds no derive. The default rules and the kind's own derive
both change what a derive writes, so a kind's default field rules, trust entries,
extractors and container rule, and its own derive, apply only once every live replica
runs the kind's `links_gate` (`source_profile.kind_gate`, read once a wave and given to
`kind_rules` for both); before that a derive applies the kind's facet rules alone,
without the profile's backport rules, under the class digests the previous build
computes, so the two builds do not retract each other's links. The `keys` class is
digested under the source's own profile, which a write keys its chunks under
(`key_outputs.key_profile`), never with the kind's defaults, so a default container rule
moves only the derive's classes. While the fleet cannot be read, a wave with an item of
the kind fails before it writes, its records read `pending`, and the re-derivation pass
marks none of the kind's sources due: a derive under either answer would retract what
the other asserts. The `github` kind's own derive aliases a synced pull request's
commits to it (`external_key`) and asserts its backport link
([a GitHub source](document-sources.md#a-github-source)).

**Trust.** Each contributor builds a link's origin with `trust_policy.origin_of` (the
rule id, the field, the item's canonical address and its stored author) and asks
`trust_policy.decide`, which answers `strong` and the id of the first entry whose set
fields all match (`container` as a prefix, `author` without case), else `lead`. The
relation's authority class is settled afterwards, once, in the writer's plan
(`settle_authority`): a `lead` relation stays a lead whatever an entry says, and a field
rule's link (basis `declared`) of a `strong` relation is strong whether or not an entry
matched. The link's `authority_rule` is the entry's id, or `relation:<name>` for a link
its relation alone made strong.

**Storage.** A profile is rows of `loom.knowledge_source_rules` under the source's
registration namespace and its id, of kinds `profile` (one row, `p_profile`, with the
switches, the field rules, the container rule, the version, the digest and the key kinds
its extractors declare, `key_kinds`, which a search's source filter reads), `trust` (one
row per entry, its position kept), `reference` (one row per extractor, its canonical JSON
and position) and `facet` (one row per [facet rule](#facets)), all in
`PROFILE_RULE_KINDS`, which the exclusion reader skips. A source with no row of its id
runs the defaults at version 0. A reader takes the rows of the source's own id alone, as
an exclusion rule's reader does, so rows a retired source left under its name are no later
source's, which starts from the defaults, and an apply writes them removed. An apply runs
under the namespace's sources lease: it reads the live rows, merges the patch, checks it
against the namespace's relation registry (`source_profile.validate`: a reserved id, a
person rule while `person_edges` is off, a rule that names people without `to` person, a
template, an unknown or retired relation, ends the relation's types refuse, an attribute
it does not define), audits `knowledge.source.profile_changed` with each rule's id and
hash and no rule text, and writes the rows at the next version. A profile equal to the
stored one writes nothing. Keys and kinds of a later build are kept as read; a row of a
kind this build runs that it cannot decode refuses an apply and a dry run (409
`profile_unreadable`, naming the row), since a change merged over the defaults would drop
what that row holds. A governance drop of the source writes its profile rows removed with
its rules.

**Search by key kind.** A kind in a search's or a document set's `kinds` that the
`key_kinds` of a readable active source's profile row hold is a key kind
(`source_filter.resolve`, `source_filter.select`): it keeps the sources that declare it,
and every leg keeps the chunks whose `keys` hold one of `<kind>:<term>` for the query's
terms (`exact_keys.kind_keys`, bound as `kind_keys`; at most 32, the terms holding a
digit first, then those holding a mark), which the exact-key leg ranks first. A kind a
source row carries (`sources.ROW_KINDS`, the worker kind `mcp` among them) is never a key
kind, so a filter of those kinds alone reads no profile. The org's profile rows that
declare a key kind are read in one statement and kept 60 s per org
(`key_outputs.declared_key_kinds`), and only the readable sources' are answered; an
apply drops this replica's entry of the org. A key kind declared only where the caller
cannot read selects nothing, as an unknown kind does, so no answer tells it exists, and
a key kind with no term in the query is refused (`key_kind_needs_query`).

**Derivation.** A derive reads the profiles of its wave's sources once (`for_sources`,
one statement per namespace, plus one for the registered ids of the names that hold rows,
kept for the sync pass), and each derivation record keeps the profile version and a
digest per class it ran (`links=<16 hex>`, over the class's fields and `trust`;
`extractors=<16 hex>`, over the effective extractors with a link or mention output, the
ones a derive runs, the container rule and `trust`, empty while the derive runs none).
The `keys` class (`keys=<16 hex>`, over the canonical JSON of the effective extractors
with a key output, in profile order, and the container rule, without `trust`; empty with
no key output) is a write-path class (`WRITE_PATH_CLASSES`): only a write whose stored
row keeps the sync as its author keys an item's chunks, so a derive stamps it from the
write that stored new chunks (`WriteContext.keys_digest`, empty when no key output keyed
them) or from a check that compared them (`catch_up`'s `keys_checked`, for a head still
at the revision checked), and otherwise keeps the record's own `keys` part. A copied
part never forces a new record version, and a failed wave's `pending` record keeps the
part its repair then copies: the failed write's digest, or for a write that stored no
new chunks and for a catch-up, which rewrites none, the record's own. A change to an
extractor whose outputs are all keys moves the `keys` digest alone, so it derives no
stored copy again. `behind` marks a copy whose record's digest differs from the stored
profile's for the classes this build derives (`derive_classes`), so a profile change
derives unchanged copies again from their stored rows; a class another build runs is not
compared, nor the `keys` class, which a derive from a stored row cannot bring current
(`applied_digests` holds both, and the re-derivation brings `keys` current, as
[re-deriving after a profile change](#re-deriving-after-a-profile-change) says), and a
build that runs no class marks none behind. A
profile row that does not decode, or a read of the profiles that fails, fails the wave,
as a failed derive does; a store that cannot answer stops the turn's catch-up, and a row
that does not decode defers that wave alone.

A record a build before the profile writers wrote holds no digest, and the defaults'
`links` digest is not empty, so the first turns after the upgrade mark every stored copy
of a source whose turns compare their copies behind: each is derived again from its
stored row, as a profile change derives it, at most 2,000 copies a turn
(`CATCH_UP_WAVES` waves of `WAVE_MAX`). Each copy derived writes a new record version
and the links its text states. The re-derivation's first lap derives the copies of a
source whose turns compare none.

**Preview.** A dry run (`source_profile.preview`) samples up to 400 of the source's
stored addresses that the caller's label scope admits, in a stable order (`cityHash64`),
keeps the first 200 the caller reads, and runs the writer's plan on each with the
candidate profile (`preview_plan`), writing nothing. It reads the heads of the sample as
a links read does (`head_rows`), keeps an item where that read's visibility check admits
its head, a mirrored copy only where search and listing also show it to the caller
([who discovers a copy](access-lists.md#who-discovers-a-copy)), and reads its text only
at the version that check read, so an item written again in between is left out; the
answer retains the proof of each mirrored copy among the drawn items that pass these
checks, so a copy written again, or access to one that ends, before the answer is sent
refuses it. It answers the rule changes by key, the sums over the sample, and up to 50
items with up to 20 links of each side: `added` (a key the item does not hold),
`changed` (a key it holds whose authority, trust entry or attributes the change
rewrites, shown as it would be stored) and `removed`. With extractors, each listed item
also holds its first 10 matches, each extractor's in the title, then in the body, in
text order, each with its span, its text and up to 60 characters either side, the end it
asserted and its outcome, and the sums gain `matched`, `read_in_part` (the items an
extractor read in part) and `match_<reason>` for each drop reason. The plan, its matches
and keys read each item as a write's derive and key step read it
(`source_profile._as_served`, the text `item_links_write.served_text` gives, counted as
a read by `hidden_reads.served`; `key_outputs.key_text`), so a passage a read leaves out
gives no match, link, key, facet value or count in either, and every span is an offset
into the text a read serves. A match across the place a passage was cut gives the dry
run the link or key it gives the write. The write reads machine blocks over the stored
text, so a block written as an HTML comment gives the write links and facet values the
dry run does not list. A range check reads the highest number among the drawn items the
visibility check admits and, for a mirrored copy, search and listing show the caller,
never the stored highest, which would count the items hidden from the caller. The answer
carries the titles and match context of the items it lists, so the dry run is receipted
as a read of each listed item at the revision it read
([read receipts](read-receipts.md#what-gets-a-receipt)).

**Moves.** When a sync finds an item at a new address, `record_move` writes, before the
fetch, `moved` aliases from the old address and from each address the old one had moved
from, under the item's new address, skipping any that already resolves to it. The
aliases carry the identity columns of the old copy's stored row, which the sync writes
the new copy with, so a user's erasure selects them with the item. A new address with no
live derivation record takes a `pending` one under the source's key before its aliases:
until the fetch writes the item, the source's catch-up retracts them by it, as for any
pending item with no stored row, and the source's removal retracts them with its other
items; the next pass that meets the move writes them again.

**Gate.** A profile write waits for the link writers' gate (`links_open`) and answers
`rollout_incomplete` (503) before it, so every live replica's exclusion reader skips the
profile rows; a refused profile on `knowledge.source.add` stores no source. A dry run,
of an update or an add, writes nothing and runs before the gate. A build that predates
`profile` writes nothing for a profile update: its transport refuses a dry run, whose
`dry_run` it has no field for (422 `UNKNOWN_ARGUMENT`), and its handler reads an apply
as an update that names no change (403 for a writer, 422 `BAD_CONFIG` for an
administrator). On `knowledge.source.add` it stores the source without the profile and
names `profile` in `ignored_args`. After a rollback the earlier build reads and erases
the links and `moved` aliases written, and retracts them with their item's deletion or
its source's removal, but its derive owns no `field:` or `stated:` link: those links
stop following their items' edits, so a URL taken out of a text or a changed field value
keeps its link until the item is deleted, its source is removed, or this build serves
again and derives every copy whose record holds no digest.

### Reference extractors

A profile's `extractors` (`server/knowledge/domain/extraction.py`) run reference rules
over each item's title and body in the derive, as the `extractors` contributor, under
`extractor:<source key>/<id>@<version>`:

- **Entries.** `{"default": "<id>"}` runs the rule Loom ships under that id at its
  shipped version, so a new shipped version runs without a profile change and its
  digest marks the copies behind; an inline rule runs as given.
  `source_profile.extractor_specs` resolves them in profile order; a default this build
  does not ship runs nothing (see compiled rules, below). At most
  `knowledge_extractors_per_source_max` run (default 64), each id once.
- **Container.** `container` names the pattern that reads an item's own container
  fields and `number` from its address, and the prefix those fields fill. A bare
  reference (`#12`) takes the container fields of the item it is in, and a `range`
  validator reads the highest number stored under the prefix
  (`documents.highest_number`, a key-prefix read of every stored version, cached 300 s
  per prefix), or the item's own number when it is larger. A failed read leaves the
  check abstaining (`range_unchecked`). The stored read matches the prefix and the
  pattern against each address as the source stored it, a mirrored copy's suffixes
  stripped, while an item's own container is read from its canonical address (scheme
  and host lower-cased, a fragment dropped): for a source whose stored addresses
  differ from that form, the pattern must match both and the prefix the stored form,
  or the stored numbers are not counted. Read in canonical form, the statement would
  lose its key-prefix range. A dry run reads no stored highest: it takes the highest
  number among the sampled items its caller may read (`extraction.highest_numbers`).
- **Matches.** The extractors with a link or mention output run in profile order and
  share the item's `knowledge_extractor_matches_per_item_max` distinct matches (default
  500; the rest are `capped`) and its scan budget, and the rules a deployment wrote
  share its 8,192 characters of reads ([linear time](#linear-time)). Each accepted match
  asserts a link of its rule's relation to its address, or a `mentions` link to the
  entity a mention names (`entity:<kind>/<value>`), strong where the trust policy names
  its origin (the rule id, the field, the item's container and author) and a lead
  elsewhere. An extractor reads its strong fields first and matches a reference once
  over the item's fields and sections, so one in the title and the body is one
  assertion, at the better authority, and one match. An end that holds a contact is
  dropped (`contact_dropped`), and so is one that names a person while `person_edges` is
  off (`person_edges_off`). A `key` output asserts nothing in the derive, and an
  extractor whose outputs are all keys does not run there. An extractor whose scan stops
  at the scan budget or the reads reads nothing more of the item: it is counted
  `read_in_part` once, plain and under its label, and its asserter is held, so the write
  keeps the live links it did not state again as stored.
- **Keys.** A write whose stored row names the sync as its author, as the derive's
  `written_by_source` reads it (the sync's own, or a rechunk or reindex of a synced
  item's unchanged text, which `writes._author_for` leaves to the sync), keys its
  chunks before it takes the source's claim (`key_outputs.keyed`): the item's profile
  as the derive reads it (`key_outputs.key_profile`, through `source_profile.for_item`)
  and, for a range check of a key output, the highest numbers stored in its container
  (`source_profile.known_numbers`), then `extraction.key_matches`, the derive's scan of
  the body under the same filters and order for the extractors with a key output, which
  share a match limit, a scan budget and, for the rules a deployment wrote, 8,192
  characters of reads of their own (a match past the limit gives no key and is counted
  `key_capped`, and an extractor whose scan stops short `key_read_in_part`). They read
  the text a read serves when no person shows a passage (`key_outputs.key_text`): a
  passage a read leaves out gives no key and nothing around it, and a match across the
  place it was cut keys as that text reads it. A person's choice is not read, since it
  re-flags the stored chunks and keeps their keys, so a passage a person shows gives no
  key either. A candidate in a hidden slide or sheet, which stays in that text
  (`MatchContext.hidden`), is counted `key_hidden` before the dedupe and the limit, so
  a value hidden first and shown later keys the chunk where it shows. Then
  `item_keys.spans_of` drops a value past 128 characters (`key_too_long`), and
  `item_keys.assign` gives `<kind>:<value>`, at the match's offsets in the stored text
  (`hidden_text.stored_span`), to every chunk that holds the whole match, or else to
  the chunk its start falls in, or, for a start in the padding before a chunk the match
  reaches, to that chunk: a write cuts each hidden passage into chunks of its own, so
  no key goes to one, nor to a held value's chunk, whose keys the insert clears. The
  extractors with a key output, and no other, compile and match in one worker-thread
  call however short the text, as the derive's run in a worker thread; a range check
  reads its numbers first, with the rules compiled in a thread of their own. A write
  whose row names another author, of a worker's copy, or of an item no source names
  keys nothing; a profile read that fails fails the write, and a stored row this build
  cannot decode keys nothing, as its derive fails and leaves the record `pending`. A
  write whose head moved before its claim, planned again there, is refused
  (`HeadMoved`, retried) when the new plan gives its row the sync as author or takes
  that away, since its chunks were keyed for the first plan's author. A hidden-text
  recheck cuts a synced text again when its new passages change the section split, show
  a passage of a text whose row keeps the sync as its author under a profile with a key
  output, which may hold a match its write gave no key, or change at all while its
  chunks hold keys, since a copy of the chunks would keep a key a passage hidden only
  now holds; it keys the new chunks the same way and hands their digest to its derive,
  and reads the profile only for a cut or a passage shown. Keys are not embedded, so
  `embed_input_sha256` is unchanged and a keys-only rewrite reuses every vector. The
  dry run runs the same matcher over the same text of each kept row in the
  contributors' thread step (`preview_plan`'s `beside`), its spans offsets into the
  text a read serves. Its range checks read the highest number among the sampled items
  its caller may read, and `key_outputs.document_keys` gives the keys a profile's key
  outputs put on a stored row's chunks, none for an ingested file's, whose chunks hold
  only its artifact's keys.
- **Checks.** An apply, a dry run and an add refuse an id two entries take
  (`extractor_duplicate`), an unknown default, more extractors than the deployment runs,
  an id a field rule has, a rule or container rule that does not compile, a key output
  whose kind is longer than 32 characters (`profile_key_kind`; the profile's schema
  holds every kind to lowercase letters, digits and `_`) or names a kind a source row
  carries (`profile_key_kind_reserved`), an output naming people while `person_edges`
  is off, and a relation the registry does not hold, has retired or whose ends do not
  fit, each with its `field` and `extractor`;
  a refused part of a rule is named by its path (`profile.extractors[0].validators[1]`).
  A change that sends neither `extractors` nor `container` checks only what its other
  keys can fail: an id a field rule takes and an output naming people. The stored
  extractors passed when they were stored, and checked again, a rule a later build
  admits or a count past a lowered `knowledge_extractors_per_source_max` would refuse a
  change that does not touch them; its preview holds the links of a stored rule this
  build cannot compile, as the derive does.
- **Counts.** A derive counts every candidate it does not assert by reason, per item
  and per extractor (`<origin>/<id>@<version>:<reason>`), and the record keeps the
  drops (`matches_dropped`). A sync turn adds each extractor's matched, linked and
  dropped counts, and the items it read in part (`read_in_part`, apart from the drops,
  which count candidates), to its source's sync state under the label of the version
  that ran;
  a label the profile no longer runs is dropped, so a new version starts at zero.
  `knowledge.source.list` answers them per source as `extractors`, zero where the
  caller is not shown the source's sync counts, and `extractor_defaults`, the rules Loom
  ships.
- **Compiled rules.** `reference_rules.compiled_json` is the one cache of compiled
  rules, by each rule's canonical JSON, so profiles that run one rule share it whatever
  their trust policies. A derive and a dry run take their extractors' rules from it,
  and the container rule from `extraction.container_of`, in a worker thread, read the
  known numbers on the event loop, and hand all three to the derive's worker thread in
  `DeriveInput`, so the contributor reads no cache; a profile check compiles in a
  worker thread too, so no compile holds the event loop. Nothing else keeps a compiled
  rule once its wave or dry run ends, so the cache's bound of 64 rules holds every rule
  a replica keeps compiled, whatever the dry runs its writers send. Container rules are
  kept apart, in `container_of`'s own cache of 64 programs, each within RE2's 8 MiB
  bound, which a writer's dry runs fill with distinct patterns too. Past 64 distinct
  rules between a replica's sources, the cache can miss every rule a wave runs, and the
  wave compiles each again: 0.2 to 3.5 ms a rule for a ticket key rule and the shipped
  rules, in that worker thread. A default this build does not ship and a stored rule it
  cannot compile (a later build's) run nothing: each derive counts them
  `extractor_unloadable` in `loom.extractor.matches`, they are logged once per source
  and digest with the org, the source and the id, never the text, and the derive holds
  every version of their asserter (`extractor:<source key>/<id>@`), so the links a
  later build wrote stay as stored. Nothing is read or written for the derive's
  extractors while `link_edges` is off; a key output keys a write either way, and a
  write's key step compiles its profile's rules the same way (`key_outputs.keyed`).

### Extractor audits

A namespace admin audits one extractor version of a source with `knowledge.links.audit`
(`server/knowledge/app/link_audits.py`), on Review queue → Link audits in the dashboard.
`sample` draws live links of the version and answers each with its owner, both ends and
the match that asserted it; `label` marks one `correct` or `incorrect`. The labels'
Wilson score interval at 95% (`server/knowledge/domain/link_audits.py`) is compared with
`knowledge_extractor_precision_floor` (default 0.95):

| Verdict       | When                                                                                                       |
| ------------- | ---------------------------------------------------------------------------------------------------------- |
| `passing`     | at least `knowledge_extractor_audit_min_labels` labels (default 50), and the lower bound reaches the floor |
| `below_floor` | as many labels, and both the lower bound and the share of correct labels are under the floor               |
| `undecided`   | any other count, no label included                                                                         |

At the defaults, 73 correct labels and none incorrect pass a version.

**Serving.** The verdict decides the authority the version's links are read at, wherever
links are read, and is never stored: a changed floor, an erased label or a new version
takes effect at the next read. A rule Loom ships (`default`) serves strong links until it
is `below_floor`; an inline rule of the profile (`deployment`) serves them only while
`passing`. A new version starts with no labels, so an inline rule's links are leads until
it is audited. A link stored strong by a version that serves leads reads as a lead: a read
with `strong` leaves it out, and `all` answers it as `lead`. An earlier version of a rule
the profile no longer runs serves leads until the backfill derives its owners again; its
`status` answers no `origin`, since the profile names the current version's alone.

The answer's `labels_to_promote` is the number of further correct labels after which the
version's links serve strong: those that pass an inline rule, and those that lift a
shipped rule's share of correct labels to the floor, which ends `below_floor` well before
a pass (from 51 correct of 60 at the default floor, 120 rather than 277). It is null when
the links serve strong already, for an earlier version, and when no number does (a floor
of 1.0).

**A version names one rule.** A version's links and labels are told apart by the source,
the extractor id and the version alone, whichever origin the rule has, so
`source_profile.check_versions` refuses an apply or a dry run that gives an id and version
to another rule (`extractor_version_reused`, 422): one the stored profile runs with other
text, or an inline rule the stored profile does not run at a version that still holds
samples or labels (one read of the table's key, only for such a rule). An apply that stops
running an inline version retires its samples and labels in one statement
(`link_audits.retire_versions`), before it writes the profile rows and again after them,
so the shipped rule of that id and version reads none of them, whether the profile names
it next or a later release ships it at that version. A shipped rule names one text at each
version, so its labels stay when the profile drops it. Removing a source, or retiring it
when its namespace goes away or its owner's authority ends, retires its samples and labels
in one statement (`link_audits.retire_sources`), after the source's row goes inactive, so
a source added again under the name, whose asserters are the old one's, starts from no
label. A label read the source and its profile before it was written, so once it is
written `label` reads them again on every replica's writes: when the source went or the
profile no longer runs the inline rule as it was, it retires the label it wrote and
answers 409 `extractor_version_not_current`. A retirement that ran before the label was
written is seen by that check, and one that runs after it sees the label.

**Serving index.** `serving_index` reads every current extractor version of an org's
active sources with its labels: the sources in one statement over the org's whole
registry (their addresses, kinds and access, no secret, config or item), their profiles
(`source_profile.read_org`, one statement for each `_PROFILE_NAMES` sources of
`server/knowledge/store/source_rules.py`, so a read costs one more statement for each such
batch of the org's sources), the label counts in one, and one more for the namespaces'
live mirrors when a source is mirrored, whose versions are listed under the mirror that
holds their copies; an org with no source that can hold links reads the first alone. The
profile row's version, which the profile read holds, is when the source's profile was
last applied, what a worklist entry waits since. The index is kept 30 s per replica from
the start of its read. Once it is 15 s old, the next links read starts its next read
behind it and takes the held one, so a links read waits on the read only when no index
of the org was read within its life. The reads that miss an org's entry at once share
one read. A label starts a read of the org's index on the labelling replica behind
its links reads, which take the held index until that read replaces it: the label counts
are read on every replica's writes, so the read holds the label, and no other org's
entry is dropped. A read of the index already running when the label lands began before
it, so its answer is not stored over the one read after the label. A source whose links
are off, a worker's source and a mirrored source in a namespace with no mirror list
nothing.
`item_links_read.scope_for` binds the pairs of owner namespace and asserter that serve
strong, within the reader's namespaces, as `StrongOnly`, in one parameter. Past what one
form field carries (64 KiB as the driver renders the pairs: about 700 to 1,500 pairs, by
the length of their names), or when the index cannot be read, it binds `EVERY_EXTRACTOR`, so
every extractor row reads as a lead, and the answer's `degraded` says so
(`knowledge: extractor_links_lead`, with `serving_over_bound` or `serving_unread`).

**Samples.** A sample is a row of `link_audit_labels` keyed by the source's registration
namespace and name, the extractor id and version, and the link's key hashed (16 hex
digits). A draw starts from 100 of the source's item addresses in hash order, read once an
hour per source and replica: one read of the source's live documents, which took 20 to
35 ms over 1,000,000 documents of one source in eleven parts on clickhouse-local, paid by
the first draw of the hour. A round opens one arm for each sample still wanted, from the
starts that have links left in turn: the first round from the start whose place is the
number of samples the version holds, each later round past the last arm of the round
before, so successive draws spread their samples over every start before one gives a
second. Each arm reads up to four of the version's links past its position, in key order,
past the samples already drawn (their ids bound once for every arm, in as many parameters
as they fill), in one `UNION ALL` statement sorted by arm, then by key. An arm is read
without FINAL, which would read its whole key range, so it stops once it holds its links:
what it reads follows how densely the version asserts the namespace's links, not how many
links the namespace holds. Where the version asserts most of them an arm reads
about two granules of `item_links` in each part that holds its range; where it asserts one
in a hundred, up to about thirteen; sparser links take more, read ahead on the statement's
threads, and the asserter's bloom filter skips the granules that hold none
(`tests/unit/test_link_audits_index.py`). A keyed read of the found links' owners then
keeps those whose newest version is live, as the write path reads them.

A link is kept only when the caller may read its owner and both ends, and when the
extractor's match that asserts it is found in the owner's live text: the extractor runs on
the title and on the body as the derive runs it, over the text a read serves
(`item_links_write.served_text`), so a link only a hidden passage states is not found; the
span counts characters in the stored title and body joined by a blank line, and a match's
output is compared with the stored row as the write path stores it, its addresses in their
stored form, its relation under its registered name and its ends swapped for an inverse
spelling. The matching of a round's owners runs in one worker thread once their text
passes 16,384 characters, as the derive's does. An arm keeps one sample a round and stops
at it, and each link it examines before that moves it past the link, left out (an owner or
end the caller cannot read, an end Loom does not store, a match no longer in the text), so
a draw reads on for up to three rounds until it has the samples wanted, and the next draw
reads on from there; an arm that reads to the end of the version's links is not read again
until the positions expire. The positions are kept per replica, by owner namespace and
asserter, for the hour from the draw that first moved them, however often later draws move
them, so a link one admin's draw left out waits at most that hour for another admin. They
move once the draw's samples are stored, so a failed insert leaves them where they were. A
mirrored source's links are drawn from its namespace's live mirror, and none while it has
none. They are read only where the caller's read plan binds the source's copies in the
mirror ([the reader's scope](#the-readers-scope)); a plan that binds another source of the
same mirror admits none of them. A call whose plan does not bind them, as under an
`include_per_item` of `false` or `"own"` or an audience, reads no sample and draws none,
so it moves no arm. A label of one of the source's samples then answers as a missing
sample, as `knowledge.get` answers a copy its read plan does not serve.

The sample records the match's characters and the owner's revision. Drawn rows carry
version 1 and every label a later one, so a draw repeated by a concurrent call never
undoes a label. Unlabelled samples are answered again before new ones are drawn. One whose
owner changed since is cut again from the owner's text now when the match is still there,
stored as a later version that a label still outranks. One whose match is gone, or whose
owner was deleted, is retired: a later version with `removed` set, which leaves the
samples answered and the unlabelled count, and whose link a later draw may take again, one
version above it. One whose owner a read of the namespace leaves out
(`copy_freshness.served`) is neither answered nor retired: it waits until the owner is
served again. One whose match is gone answers `stale` and no text in the call that
retires it, after the fresh samples, so stale samples never fill an answer. The unlabelled
samples are read 50 at a time, in sample-id order, until the call holds as many with text
as it answers, and never more than one batch past what its count takes, so a call reads
what it answers, and samples the caller cannot read, which another admin may label, cost
it at most that batch. An answer that serves a span records a read receipt for the owner,
and it retains the proof of each mirrored copy its samples rest on, their owners and ends,
so access to one that ends before the answer is sent refuses it. Only the samples
answered are built, so neither a receipt nor a proof names an owner the answer leaves
out. An owner is checked on the head a links read reads, with the label columns its
check reads (`item_links_read.head_rows`, `visible`).
The reads of `link_audit_labels` read every replica's writes, so a call sees the samples
and labels an earlier one wrote, and so does the liveness check of the found links, as the
write path reads them; the draw's arms and its reads of the items do not wait on them.

**Worklist and counts.** The `extractor_audit_due` worklist kind lists, for a namespace
admin, each current version of the namespace's sources that serves leads, with the labels
it still needs (`state`: `too_few_labels`, `undecided` or `below_floor`).
`knowledge.source.list` answers each extractor's `serving`, `labels`, `lower_bound` and
`labels_to_promote` to a namespace admin. Each `knowledge_source_governance` pass counts
the versions below the floor across the deployment, over the orgs that hold labels, into
`loom.extractors.below_floor`. A pass reads the orgs in turn from the one past the org the
last pass read, and counts an org its deadline leaves unread as the last pass that read it
did, so a pass cut short goes on at the next. A count publishes nothing until the
process's passes have read every labelled org once, as after a restart, since an org
none of them read would count 0; neither does a failed count, and the last one ages out
([LoomExtractorBelowPrecisionFloor](../operations/alerts.md#loomextractorbelowprecisionfloor)).

**Gate.** `sample` and `label` show stored item text around each span, hidden passages
too, so only a person takes them over HTTP (`document_rules.require_person`): an agent's
token, and any call over MCP, is refused with 403 `person_only` and
`refused_action: "link_audit"` before any read. `status` answers counts, the interval and
the serving state, no item text, so any namespace admin's token reads it over HTTP. A
`sample` is refused with 403 `field_class_not_granted`, after that check and before any
read, where a [field class](sharing.md#field-classes) of the source's namespace is hidden
from the request, as it masks no title and no span; a titled end stored in another
namespace where one is hidden is named with its title `masked`. `sample` and `label` wait
for the link writers' gate (`links_open`, 503 `rollout_incomplete` before it) and take
only the version the profile runs now (409 `extractor_version_not_current` for an earlier
one). `label` takes only a sample whose owner is still at the revision its span was cut
at, the text the labeller was shown (409 `audit_sample_stale` otherwise: a later `sample`
cuts it again when the match is still there); `status` reads any version up to the current
one, and an earlier inline version reads no label, since the apply that stopped it retired
them. A version above it, or an id the profile does not run, answers 404.

## Reading links

`knowledge.get` with `links` walks the served item's links, or those of the items it
names, hop by hop into `graph`
([reading an item's links](../features/knowledge.md#reading-an-items-links)).
`server/knowledge/app/item_links_read.py` reads them; the pure steps are in
`server/knowledge/domain/item_links.py` and the statements in
`server/knowledge/store/item_links.py`. A read runs only once every live replica runs
the tables' migration (`LINK_STORE_MIGRATION`); before, it answers an empty graph and
reads nothing. A `knowledge.get` of one document with `links` is priced as the `links`
budget shape at depth 1 and as `links_walk` past it (`OP_SHAPE_BUDGETS_P99_MS`), not by
the op's 30 ms budget; a read of several documents keeps the `items` shape.

### The reader's scope

A read takes the namespaces a knowledge search addressed to the same namespace reads:
the namespace itself and the caller's fan-out (an end user's token reads the namespace
alone), the fan-out cut at `knowledge_search_max_namespaces`, whose remainder the answer
counts in `namespaces_unread_count`, and the namespaces of the items a read of several
names, each authorized already. To these it adds the mirrors of the sources the caller
is admitted to (`source_access.prepare`) and its label scope (`label_scope.scope`). A
link row is read only when its owner namespace is one of them. `prepare` binds no mirror
when the request's per-item scope serves no item (`include_per_item` `false` or `"own"`,
[which reads serve per-item content](access-lists.md#which-reads-serve-per-item-content))
or the request names an audience that narrows it
([reading for an audience](sharing.md#reading-for-an-audience)), so such a read reads no
mirrored copy's links. Under that audience the gate admits a namespace only when the
audience reads it too, so a link and its ends are served only to what both may read.

### One authority rule

Every link read takes its authority term from `authority_terms`, so an edge shows the
same authority and asserters on every path. With `strong` (the default) a read keeps
the rows stored strong and not downgraded; with `all` it keeps every row, a downgraded
row served as `lead`. A row is downgraded when its asserter is an extractor version the
scope does not let serve strong links ([extractor audits](#extractor-audits)):
`EVERY_EXTRACTOR` for every `extractor:` asserter, or `StrongOnly` for every one but the
pairs it names; every scope binds one of them. Under both, a row of a decision relation
is kept only when `lineage:decision` asserted it, so a row another writer stored under one
of their names, such as an earlier build's, is never served. The term is one of two fixed
SQL texts with every value bound, and it filters in the statement, before the rows are
joined, so a strong link read with `strong` lists no lead asserter.

### The end read

An item is linked by the keys of its address (a mirrored copy's without its suffix), of
the stored forms of that address (`source_links.document_addresses`) and of the
addresses its aliases name it by: the aliases it asserts whose canonical address is its
own stored address, or a mirrored copy's without its suffix (`address_alias_owners`, the
first 64 in key order, so every read takes the same ones); an alias it asserts for
another item names that item, not it. The aliases of every node of a hop are read
together, in chunks that each fit one form field and hold each item's names whole
(`ch_params.chunks_multi`). `end_rows` reads `item_link_ends` with one `UNION ALL` arm
per key, 128 arms to a statement and four statements at once, each arm in the key's
order `(relation, direction, other_key, namespace, owner_uri, asserter)` with its own
`LIMIT`. A position is spelled out a column at a time, which the primary index prunes
by, and `direction` is read as the column itself, so it compares by its enum value.
FINAL keeps the newest version of each assertion, and a removed row is left out; a read
at a time keeps the rows live then (below).

A page is `max(want, knowledge_links_hub_degree) + 1` rows per key, `want` being the
links the caller needs. Inside one read, a key's next page starts past the furthest
row of its page before (a `RowPosition` over the six key columns), whatever order the
statement sent them in, so a link asserted by more owners than a page holds still
advances. A link is whole once every key that has not
ended has read past its `(relation, direction, other_key)`; a page carries a link that
is not whole into the next, and a link's rows are checked only once it is whole, every
row of it at hand. A read stops when it holds more than `want` whole links, and keeps
the first `want + 1` of them in key order, or when its keys end. Since each link is
checked with all its rows and its other end is resolved from them alone, which links a
read serves does not move with the size of its pages.

### Resolution and visibility

The other end of each row resolves at read, so an item stored after the link that names
it resolves on the next read, with no job:

- an entity address is a node of state `unresolved`, with the entity's kind;
- a board address, `github://<owner>/projects/<n>`, is a node of state `unresolved` and
  kind `board`, since no item is stored at it (`github_boards.board_at`);
- otherwise one alias read by key over the owner namespaces picks the alias of each key:
  a move before a lookup form before an external key, then the newest, then the first by
  namespace, address and asserting item. An alias counts only when the reader may read
  the item that asserts it, as a link's owner; in a mirror, whose source mappings name no
  item whose access list could be checked, only a copy's own alias counts;
- the candidates are where the alias names the item, then each stored form of the
  address in the namespace of each item asserting that link that the reader may read,
  by namespace and address, then in the seed's; in a mirror each form is read as the
  copy of each admitted source. An item the reader cannot read never decides where an
  end is found, so it never makes a readable link appear;
- one head read per namespace answers the candidates, the aliases' owners and the new
  link owners together; the first live head the reader may read wins, else a deleted one
  (`gone`), else the row is dropped, as one that names nothing. A move names the end's
  own address in `moved_from` only when the item it names is the one found;
- two links to one address asserted in different namespaces may so find different
  items, but an edge names its ends by address alone: among the links one read keeps,
  an address names the first live item a link toward it finds in key order, else the
  first deleted one, and every other link toward that address names that item too,
  keeping the proofs its own end rests on. The `revision` a link names marks the node
  `revised` only when that link's own end found the item the node shows.

Each end key is bound as one parameter of its arm, 128 arms to a statement. The alias
keys and a namespace's head addresses are cut to what one form field carries
(`ch_params.chunks`). The statements of each kind run four at once. The owner
namespaces are bound whole.

A head is readable when the caller reaches its namespace and the address is not a copy
withheld from reads (`link_targets.readable`) and its label scope admits the row
(`label_scope.admits`); a mirrored copy needs its access list to admit the caller now
(`ReadPlan.check`), which admits nothing when the plan could not be read, and a deleted
copy is never read. A row is kept only when its owner is live and readable and its other
end resolved, and only then is it joined into a link and counted: `degree`, a cut's
`remaining` and every cursor count readable links alone. A decision address resolves to
no head and its owner has none, so a lineage row is dropped and counted nowhere. A node
shows the namespace a reader reads an item in, a mirrored copy's registration rather than
its mirror, and never a copy's suffix, and the kind of source that wrote it, read once for
the seed and the nodes an answer serves.

A mirrored copy an answer serves, as a node, as the copy whose alias named a node, or
as the item asserting a served link, keeps the admission its check returned. A link
served from a node past the items read also keeps what that node rests on, so a page
that serves a copy's links without the link that reached the copy still holds its
proof. The answer retains their proof (`source_publication`), which checks each copy
again before the answer is sent, so access that ends between the read and the answer
refuses it, as for every other read that serves a copy.

A finding's address, `record:<namespace>/<schema>/<key>`, resolves to its record rather
than a document head, as an owner and as an other end (`findings.resolve_records`): one
keyed head read of the records for every finding address of the batch and one schema read
per distinct schema, gathered, and neither when the batch holds no finding address. The
record is a live node of kind `record` in its own namespace, titled with its title
field's text (at most 200 characters) or `<schema>/<key>`. It resolves only in a
namespace of the reader's own (`scope.namespaces`: a mirror or a shadow holds no record)
whose rows the reader's label scope leaves none out of (`LabelScope.leaves_out`: the
record's own label columns are not read), only for a token not bounded to one user, since
records are keyed with no user, and only while the record is active. Otherwise, and when
either read fails, the finding's links are dropped and the read still answers; when a read
fails, `degraded` names `knowledge: finding_records_unread`. A row a finding owns is kept
when its record resolves in the row's namespace, which then counts as the namespace of an
item asserting the link the reader may read.

### Joining, order and cursors

`collapse` joins the rows of one `(end, relation, direction, other end)` into one link:
every asserter once, the strongest authority, the best basis among its strongest rows
(declared, decided, stated, inferred), the attributes of its strongest row first in
asserter order, the union of their validity and the newest assertion. `merge_forms` then
joins the links whose two ends resolve to the same nodes under one relation and
direction, so two address forms of one item name one link. An edge is rendered from the
seed's side: its relation's inverse name for a link to the seed (`render`).

A node's links are served strong before lead, newest first, then in key order
(`hub_order`). An item read is read over the first 20,001 links it holds
(`SEED_ORDER_MAX + 1`); one with more serves the rest past that block in key order
through its node's own `next`, and a page never crosses from the block into that tail.
A tail page names no `degree`: it counts from its position. A node is an item, keyed by
its resolved address, so two address forms of one item are one node however many
relations name them. A cursor names a node by its address key, the last link served
there (`LinkPosition`: rank 0 or 1 in the sorted block with its recency, rank 2 in the
tail), the hop and the first page's time, bound to the caller and to a digest of the
items read and every field that selects or bounds links (`walk_digest`; `as_of` only
when sent, and `derived` never: only a first page walks the derived rules). A rank 0 or 1
position re-reads the block, sorts it and serves what follows; a rank 2 position reads
by key range past its link. A position always names a whole link, so a page never
splits one link's asserters.

### Walks

A read (`read_links`, `read_item_links`) walks hop by hop from the items read, every one
at hop 0. Each hop is one
`node_links` call over its frontier: the items read with `want` 20,000, every later
frontier with `want` `knowledge_links_hub_degree`. The nodes a hop reaches are read
before the next hop is planned, which gives each its degree: a node past the hub degree
is a hub, listed with a `hub` cut whose `next` reads it alone with the hops left, and
left out of the next frontier; an item read is never a hub. A node reached at the last
hop is not read. An entity node and a `gone` one are not walked through, so a deleted
item's links, retracted or about to be, are never walked from whichever path reaches it.
A walk reads one node per address key, as it starts from one item read per key: an item
reached at the key of a node read before, or reached later in the same hop, is listed
and not walked through, since the links read at that key are the first node's.

`_Walk.expansion` takes the links each node serves: `limit` at most, a node past it
carrying a `limit` cut whose `next` reads that node alone at depth 1 from the position it
stopped at. `plan_hop` orders a hop's links, its frontier by address key, then each node's
links in served order, and keeps each once: a link is served from the first end the walk
reads it at, keyed by its two node addresses and stored relation, and a node is listed
once, at the first link that reaches it, with that hop. `take_steps` fills a page with the
links past the cursor while the nodes they reach fit the node cap less the items read (one
node at least), so edges between nodes already listed never stop a page.

A walk serves its links in one order: hop, then the node's address key, then the link's
position at the node (`WalkPoint`). A page that stops at the node cap names a `nodes`
cursor at its last link; a graph cut to the reply budget names a `reply` cursor at the
last link that fits, and asks for the graph alone. Either replays the walk from the
items read, at the first page's time, skipping every link up to the cursor's point while
still marking what it reached, so each node and link is served once across the pages. A
replay reads every hop before its cursor's again, and the look-ahead of each reads every
node that hop reached, `knowledge_links_hub_degree` + 1 rows a key. So a page reads
again the nodes the pages before it listed, beside its own, and its cost grows with how
far into the walk it is, not with the node cap alone; the `walk_last` arm of
`bench/link_reads.py` times the last page of a walk the node cap cut. A `limit` cursor,
or one whose position is in a node's key-order tail, serves that one node's links past
its position at depth 1, as a read of one item at depth 1 always has. With `limit` set,
every cursor of such a page is a `limit` one, since a replay serves an item's first
`limit` links alone; a `nodes` or `reply` cursor past those, which a build that reads at
depth 1 alone names, serves that item's own page the same way (`_Walk.own_page`), from
the read of the item the walk already made.

The graph is fitted in what the reply budget leaves (`answer_graph`, `Room`), so the
transport never cuts the answer again, which would drop the page's own `next`. A read
of one document measures every other field it keeps first, and with text the least
page of it (`fetch_page.PAGE_MIN_CHARS`), so the graph never leaves the text no room;
the page is then fitted with the graph in place. The graph is measured as dumped, with
each continuation in it as the reply names it (`item_links_read.graph_chars`): over MCP
a continuation names a tool, and through `loom_op` it is longer than its dump. A read of
several fits its items beside the least graph the answer serves, measured the same way:
the items read and no link, cut with the room's reason and its `next`, and the graph
then takes what the items leave. A graph cut to the budget serves the items read and the
most links that fit; one that fits not even the items read is refused with
`ReplyBudgetTooSmallError`, as a graph alone that fits no link is. The least budget a
refusal names measures each continuation at the widest `reply_chars`
(`widest_continuations`), so the call sent back with it is served. The graph is kept
whatever `fields` names. A read with `links` whose `fields` name `source_uri` alone, as
each graph's `next` does, asks for the graph alone and reads no document: of one item,
it finds the item as a read of several finds each (`seed_refs`) and answers `found` and
the graph. Any other `fields` read the document whole (`item_links_read.graph_only`).
Where it finds no live item the reader may read, as before every live replica reads the
link tables, and for a read that asks for a draft or reads its source (`fresh`), the
whole read answers, so a renamed address keeps `replaced_by` and a document held as a
draft its drafts. The `cut.next` of a page of the text sends no `links`.

Three bounds are read once a request (`WalkLimits`): `knowledge_links_traverse_max_hops`
clamps `depth` and is named in `applied`; `knowledge_links_traverse_max_nodes` caps the
nodes of one answer, the items read included, with one node reached at least past them
so a page always moves the walk on; `knowledge_links_hub_degree` decides hubs and sizes
every page. `knowledge_links_traverse_max_seeds` bounds the items of a read of several,
checked before anything is read.

### Reading as of a time

`as_of` turns the arm's `removed = 0` into `asserted_at <= at AND (removed = 0 OR
removed_at > at)`, with `valid_from` and `valid_to` held to `at` too, an epoch end being
open. The arm keeps FINAL, so it tests the newest version of each assertion against
`at`, and a page stays bounded by its `LIMIT`. Two limits follow: a link live at `at`,
retracted later and asserted again after that, carries its new `asserted_at` and is
absent at `at`; and attributes changed after `at` are served at their new values. A read
of every version up to `at` would lift both, but it would read every version of a key
past a position, so a page would no longer be bounded. `as_of` selects the links that
held then, while each node and each end is resolved as it is now: an item deleted since
reads `gone` and is not walked through, and a moved one shows its current address. A
read without `as_of` pins the
time its first page starts, to the millisecond, and reads every page at it, the first
included, with the same assertion terms and without the validity terms. So a link
asserted after that time, by a writer whose clock runs ahead or between the pin and the
statement, is absent from every page alike, and a replay skips exactly what the pages
before it served.

### Expanding search hits

`search.query` and `knowledge.search` with `expand.links` add each knowledge hit's links
under `linked` once the answer is ranked, trimmed and cut
([expanding hits with links](../features/knowledge.md#expanding-hits-with-links)).
`server/knowledge/app/links_expand.py` runs it last in each handler and builds the
coverage leg `links_expand`; `item_links_read.expand` reads the links.

- **Where each hit is stored.** A `knowledge.search` hit of a mirrored copy knows the
  copy's mirror and suffixed address. Any other hit shows only its namespace and
  address, and its item is the first of the namespace's own document, its readable
  shadow's and each admitted source's copy that has a live head the reader may read,
  the order `knowledge.get` of that address reads them in. A known copy is checked as
  well, so every seed is an item the reader may read, whatever the search served at
  its address. A hit stored nowhere carries nothing.
- **Each hit as its own fetch.** A hit reads as `knowledge.get` on it does, in the
  namespace it is shown in: that namespace's relation registry resolves `relations` and
  renders each edge (`following`). A hit whose namespace lacks one of the names carries
  nothing, as the fetch there refuses it. A name that neither the addressed namespace
  nor any namespace the search reads registers is refused before the search runs
  (`prepare`), so the refusal does not turn on which hits ranked. `knowledge.search`
  hands it every readable namespace of the scope its search resolves (`_search_scope`:
  the fan-out, a named set, or a collection and what is inside it), those past the
  namespace limit included, since a source filter reads a selected source there in
  place of a namespace that holds none (`resolve_scope`). `search.query` hands it the
  namespaces its plan's knowledge section reads, the repository's among them. Every
  registry holds the seed relations, so that scope is resolved, and its registries read
  in one statement of their relation verbs (`load_relations_of`), only for a name the
  addressed namespace lacks; only the registry reads carry the expansion's query tag,
  as the scope is the search's own read. `search.query` checks once its plan has
  refused what it refuses, a past time among them, as `knowledge.search` does, and only
  when its knowledge section reads. The check runs within the op's latency budget. When
  a registry read fails, `prepare` refuses nothing and keeps the error, the search runs,
  and the leg is `unavailable` with no hit expanded; past the budget the leg is
  `cut_off` (`deadline`). A node's state is read over every link the read gathered to
  it, as the fetch's page holds them.
- **One read for the page.** The scope is the one `knowledge.get` addressed to the
  search's namespace reads, with the namespace of each hit it expands added, so a hit
  can carry a link an item of another such namespace asserts, which `knowledge.get`
  addressed to the hit's own namespace does not read. A hit shown in a namespace that
  lacks one of the relations is neither placed nor added to the scope; when no hit's
  namespace registers them, no scope is built and the leg is `searched` with no hit.
  `with_keys` reads the owned aliases of every hit in one statement per form field's
  worth of hits, and `node_links` reads the ends of every hit in one
  paged end read, a hit's own rows trusted because its item passed the reader's check.
  Two items of one address share their keys, and the read gives each row to one seed,
  so items that share a key, or whose namespaces read other relation pairs, read in
  separate batches (`disjoint`).
  `want` is `max(limit, knowledge_links_hub_degree)`: an item with at most that many
  links reads all of them and serves the first `limit` in the order `knowledge.get`
  serves, and a busier item is cut without `remaining`.
- **Bounded work.** The reads run within what is left of the op's latency budget; past
  it the leg is `cut_off` with `deadline` and no hit is expanded, so the outcome names
  no hit. A read that times out on its own before then fails the expansion instead. As
  in `knowledge.get`, no cap bounds the pages a read makes. Rows the reader may not
  read fill no seed, so only an item whose rows are mostly out of reach reads past its
  first page, and a cap on pages would answer differently for just those items,
  telling the reader that rows it cannot read exist. A deadline cut follows the
  load as much as the rows read, as the fetch's own time does.
- **Private work.** The scope's source plan may be the first read to mark the request
  mirrored, so the reads after it, and the note of a failure, run as private work
  once the request is marked (logs reduced to codes, no instrumentation).
- **Nothing else moves.** The expansion sets `linked` and `linked_cut` on the hits the
  answer already holds and reads nothing else of them. It runs outside the answer's
  coverage tally, so a copy its reads leave out counts nowhere. It fails alone: the
  error is caught, the hits stay as ranked, and the leg is `unavailable` with the
  error's code. Under a reply budget both ops' `ReplyShape.shed` (`shed_linked`) gives
  the linked items up before the transport drops or clips any hit, a step at a time
  from the last hit: first `linked`, the hit keeping a `linked_cut` with reason
  `reply_budget` and the fetch that reads them, then that cut, which leaves the hit as a
  search without `expand` serves it. The fetch is built from the call's own `expand`, so
  a page of a `search.query` listing by date names its next page with the first call's
  `expand` (`parked._listing_next`), as it names `fields`. Each page checks that
  `expand`'s relations again, so a page whose caller no longer reads a namespace that
  registers one refuses with 422 `relation_unknown`. The fit does not rewrite the leg,
  whose `hits` counts the hits as expanded: a budgeted reply with `expand` keeps the
  hits, `truncated` and `cut` of the same reply without it, and a hit left with neither
  field is still counted.

### Derived rules

A derived rule is a relation computed at read from a path of stored relations, with a
facet of the linked items to return. It is a `relation_verb` entry whose `derived_json`
holds its path and facet, registered with `namespace.register_ontology` and `derived`
([reading an item's links](../features/knowledge.md#reading-an-items-links)).
`server/knowledge/domain/derived_rules.py` parses and stores it, and
`server/knowledge/app/links_derived.py` walks it.

- **Registering.** A path has 1 to `knowledge_derived_rule_max_path` steps (default 3,
  at most 4). Each step names an accepted stored relation of the namespace by any
  spelling and the way it is followed: `out` along it, `in` against it. An inverse
  spelling is stored as its relation with the direction flipped, and the last steps of a
  path, never the first, may be `optional`. The refusals, first match:
  `derived_path_too_long`, `first_step_optional`, `optional_before_required` (an
  optional step a required one follows, which would change nothing), then per step
  `unknown_relation` and `derived_of_derived`, and `unknown_facet` for a `project` that
  no source of the namespace declares, naming those that are. A rule takes none of the
  seven relation fields (`derived_relation_fields`). A live name keeps its kind: a
  stored relation becomes a rule only once it is tombstoned, and a rule becomes a stored
  relation the same way (`relation_kind_change`); a seed relation, which a namespace
  hides but never tombstones, never becomes a rule. A rule's name is
  a spelling no other relation may take, and a link stated under it is refused
  `derived_relation`, so no link is stored under a rule's name. Nor is it a memory verb:
  the memory extraction prompt, the triple writer and the typed facts reads leave rules
  out of the namespace's vocabulary, so a memory fact under a rule's name is
  unregistered. A rule is written only once every live replica runs migration 385
  ([rolling upgrades](rolling-upgrades.md), rule 761).
- **Where a path ends.** At its last step, or before any of its optional last steps:
  `[a, b?]` ends after `a` and after `b`, `[a, b?, c?]` after each, `[a, b]` after `b`
  alone.
- **Walking.** `knowledge.get` with `links.derived` walks, after the links read, the
  accepted rules of the item's namespace that `links.relations` names, or, with
  `links.relations` unset, the first 16 by name, from the item read. A paged links read
  walks them on its first page: a page read with `links.cursor` carries no derived link
  and `derived_warnings: []`, and a read of several documents walks none and names
  `links.derived` in `ignored_args`. Each step reads the links of the items the step
  before reached, under its one relation and direction, through `node_links` at the
  links read's time (`as_of`, else its first page's): the end read with the reach, label
  and authority checks above, so an item the reader may not read is never reached, and
  no path continues through it or names it. An entity and a deleted item end no path and
  are not walked through, and a path never returns to the item read. The first step
  reads up to the node budget the links read left, `knowledge_links_traverse_max_nodes`
  less the nodes it served; each later step reads `knowledge_links_hub_degree` links per
  item, and an item with more is a hub no path continues through, so raising the setting
  also lets rules pass busier items. A step from more items than a links read starts
  from, `knowledge_links_traverse_max_seeds`, stops the walk. Each item a rule reaches
  costs one node of the budget, however many paths reach it. Rules run four at a time;
  each wave splits what is left evenly and takes back what its rules did not use.
- **The answer.** Each item where a path ends is an edge from the item read under the
  rule's name, with `derived: true`, `basis: inferred`, `hop` the length of the path,
  `via` the addresses it passed and `authority` `lead` when a link on the path is a
  lead. For a rule with a `project` it carries `projected`, up to 32 of the linked
  item's values of that facet, read by where the item is stored, in one keyed read of
  the facet table for the rule's ends. An item that several paths reach keeps the
  shortest, the one of strong links at the same length. The items the edges pass are
  nodes at the first hop they are reached, their kinds read in one read per rule. The
  derived links join the graph whole (`LinkWalk.derived`): a graph the reply budget cuts
  leaves out stored links, and the answer retains the proof of each mirrored copy a path
  rests on, as it does for the links it serves.
- **Warnings.** `graph.derived_warnings` says why a rule answered fewer links:
  `relation_retired` (a relation of its path is no longer an accepted stored relation,
  and nothing is read), `nodes`, `seeds`, `hub`, `rules_capped`, `rule_unreadable` (a
  stored form this build cannot read, which `namespace.list_ontology` lists as a rule
  with an empty path) and `rule_too_long` (a path longer than
  `knowledge_derived_rule_max_path` allows now, stored before the limit was lowered;
  `namespace.list_ontology` still lists it whole, with the limit in `derived_max_path`).
  `nodes` and `seeds` also set `truncated`, and count the walk as `cut` in
  `loom.links.derived_evaluations`; a `hub` alone does neither.
- **Under a rule's name.** A links read skips the rows stored under the rule names of
  the registry its relations resolve in: `knowledge.get` the request namespace's at every
  hop, a search's `expand` each hit's namespace's, `linked_to` and `not_linked` the
  addressed namespace's, and the bisect's read of an issue's causes the tracker
  namespace's. A relation tombstoned before its name became a rule keeps the links stored
  under it; they are not served beside the rule's, and a filter that names the rule
  matches none. The names are that one registry's: a read that reaches a namespace whose
  rules differ reads a row stored there under one of its rule names when the reading
  registry holds that name as a stored relation. `node_links` takes the names to skip
  from every caller (`RelationIndex.derived_names`), so a new reader cannot leave them
  out.
- **Nothing stored.** Each read computes the links again from the links as they stand,
  so a changed, moved or erased input link or item changes the next answer, and nothing
  a rule derives needs erasure: `derived_json` holds relation and facet names only.
  `loom.links.read` times each rule's walk under the label `rule`, and
  `loom.links.derived_evaluations` counts the walks by outcome.

### Filters

`linked_to` and `not_linked` on a knowledge search
([link filters](../features/knowledge.md#link-filters)) are compiled once a request, in
`server/knowledge/app/link_filters.py`, into the `(namespace, source_uri)` of the
documents they keep or leave out, before any leg reads. Every leg's scope over
`loom.chunks` carries them as one `IN` or `NOT IN` term, the pass over a mirror's copies
too, each list bound in as many parameters as it takes, so a filtered page fills from
the documents the filter keeps. Both read links as a links read does, under the reader's
scope and the one authority rule, through `node_links`; a filter sent and not compiled
keeps no document.

- `linked_to` seeds `node_links` with the item at its address in its namespace
  (`seed_refs`) and `want` `knowledge_links_traverse_max_nodes`; a degree past it
  refuses. Each live end it resolves is the copy kept, an entity end none. The item's
  namespace widens this read's scope alone, so the links `not_linked` counts do not
  depend on it.
- `not_linked` reads all its candidates first, a page of 1,000 at a time in key order
  (`witness_candidates`): the live documents of the namespaces searched and of the
  mirrors holding copies of sources registered there, under the label scope, the
  withhold bound of unverified copies (`copy_freshness.withheld`) and the filters a
  document row answers as its chunks do. A copy whose stamps could not be read stays a
  candidate, since a leg that reads them later may serve it. The source filter's homes
  (`documents.source_homes_term`, the legs' term), the tag filter and the URI prefixes
  are exact; a date bound passes a document dated by its write time, and one of the
  kinds an unset `date` compares by creation whose creation time passes, and a creation
  bound passes one that records no creation time, so the candidates are never fewer
  than the legs read. A candidate past twenty pages, read by a page of one, refuses
  before any link is read. Then each page's candidates the reader may read seed one
  `node_links` call with `want` 0, which stops a candidate at its first whole link, each
  keyed as a links read keys an item (`with_keys`); seeds that share an address key (two
  copies of one address) are read in separate calls (`disjoint`), since a call gives a
  key's rows to one seed. More holders than `knowledge_links_traverse_max_nodes`
  refuses.

Every refusal names the field, the bound and the narrowing to send. `search.query`
compiles the filters before it prepares the knowledge scope (`compile_links`), so a
refusal answers the whole request; `knowledge.search` compiles them onto its input
before its first leg, so the glossary's pass reuses them. A later page of a filtered
search rebuilds its input from the call's arguments, so it compiles them again for the
parked refs of the namespaces' own documents it reads, and compiles nothing when it holds
none: `linked_to` as the search compiles it, and `not_linked` over the documents of those
refs alone, in their namespaces whatever the source filter selects now, with no candidate
read and no bound, since the page's first answer kept those documents under the bounds.
A source gone since the first answer refuses no page. A later page of a `search.query`
listing by date also plans its knowledge section from the call's arguments
(`_listed_on`), for the documents past its cursor, its facet counts and `set_changed`:
that compiles both filters over the scope under their bounds, as the first page does,
so a filter past a bound by then refuses the page, its parked refs included.

The terms ride on `HybridSearchQuery` beside `docset`, not in `DocSetFilter`: a list
of documents is bound across several parameters (`ch_params.one_of`, `none_of`), and
the pure document-set filter cannot import that module. Every statement of a request
binds the same lists, so their terms are rendered once and kept for the last few
requests.

### Authority in cause ranking

`code.bisect_candidates` with an `issue_number` takes the issue's causes from its
`caused_by` links (`server/code/app/bisect_causes.py`), read at the keys of the issue's
address: the address, its lookup forms and the aliases of the item stored at it in the
tracker namespace. The scope is that of a links read addressed to the tracker namespace,
whose row names the issue. A `node_links` read with `authority_terms(scope, "all")`, in
which a downgraded row counts as a lead, as a fetch with `authority: all` shows it, pages
through the rows until it holds more than 64 links or the rows end. A read cut short
keeps its first 65 links in key order, so leads at the issue could cut a strong link
out of it: only then does a second read take the strong links alone, with
`authority_terms(scope, "strong")`. The issue seeds the reads as an address, not as a
served item, so the owner of every link is checked: a link whose owner the caller cannot
read is dropped and counted nowhere. The reads share the bisect's budget
(`LOOM_TRACKER_LIVE_BISECT_BUDGET_MS`, or less when the call's deadline is nearer, and
none when too little of it is left); past it, or on an error, the causes are the
tracker's edges alone, and a cut by the deadline is named `cause_links` in
`partial_reason`. A record that already names the introducing commit is answered
without them, unless the call re-scans.

The reads keep each other end as stored (`ends="stored"`): a pull request usually lives
in the tracker and need not be a stored document, which a resolved read would drop. An
end counts when its path is `/<owner>/<repo>/pull/<n>` for one of the tracker's
repositories, at the strongest authority of its links, and only once the tracker
answers its `repo#number` as a pull request row under the authorized tracker namespace,
so another repository's row of the same number neither stands in for it nor drops it.
The tracker's edges are those of the issue's own `repo#number`, not of another
repository's item of the same number. One row read asks at most 64 refs, strong links'
first, then the tracker's edges', then the leads of links; any other end is used
nowhere. The causes are keyed by number: of two repositories' pull requests of one
number, the first asked is kept. A scanned candidate is a cause's pull request when it
has the web address of the cause's tracker row, compared ignoring case, so another
repository's pull request of the same number in the scanned pool is neither marked nor
taken for it.

- **A strong link** names the culprit: its pull requests, at most 8, are the candidates,
  scored 3.0, the scan is not run and the verdict is `graph_named`. On a re-scan the scan
  runs, and a pull request a strong link names is marked `named_by: caused_by_edge`
  where it ranks or, when the scan did not reach it, appended at 0.0 whatever its merge
  time: it is the record's claim the re-scan checks. As no scan hit, it never turns
  `no_candidates` into `candidates`.
- **A lead**, a link no trusted asserter wrote or a tracker `caused_by` edge, which
  carries no provenance, names no culprit and does not stop the fix candidate's read.
  The scan runs, and once its ranking stages have ordered the pool, each pull request a
  lead names, at most 8, is marked `named_by: caused_by_lead`. It keeps its scan score
  and is placed below the candidates the pool's order ties it with: its neighbours of
  the same demotion tier and the same fused score or, unfused, the same score with the
  symbol bonus. A place a later stage gave on other evidence (a later pull request's
  cause statement, the fix's blame, the rerank) is kept. A lead the scan did not reach
  is appended at 0.0 only when the tracker holds it as merged at a known time no later
  than the report and inside the bounds the scan holds its own candidates to: a release
  of the scanned range or, with none, a merge inside the scan's time window. With
  neither, as when no failing version is known and no scan runs, the report alone
  bounds it. As no scan hit, it never turns `no_candidates` into `candidates`.

A machine block's `caused_by` link is strong only when its author is listed and a trust
entry matches ([machine blocks](#machine-blocks-and-boilerplate)), so a block by any
other account is a lead, and it never skips the scan.

### Closure in the code plane

The code plane reads which merged changes close an issue from `fixes` links
(`server/code/app/closing.py`,
[which changes close an issue](../features/code-index/history-and-prs.md#which-changes-close-an-issue)).
The `code_pr_history` worker runs the shipped `closing_references` rule over each merged
change's description (`server/code/domain/pr_links.py`) and states one link from the
change's address (`github://<owner>/<name>/pull/<n>`) to each issue it names, asserted
as `extractor:code.closing/closing_references@<version>` with the writer
`worker:code-pr-closing`. The one trust entry makes a reference into the entry's own
repository strong and any other a lead. Each change's links and its derivation record
are owned by `code:closing/<change address>`, an address where no caller writes a
document: every document route but an exempt one (a source's, an import's, an internal
rewrite's) and a removal answers 422 `closing_address` there, whether or not a document
is live (`document_review.refuse_reserved_address`), and so does a draft's publish. A
document an exempt route or an earlier build stored there keeps apart from the change's
rows in every wave that derives it, a write's or a deletion's (`on_wave`) and the
catch-up's (`catch_up_wave`), through `item_links_write._at_closing_owner`: its write
gives it its lookup alias and its deletion retracts the rows it owns, while the closing
extractor's links stay as stored (`Entry.held`) and the derivation record stays the
change's. A failed wave of it marks no record `pending`, since the record is the
change's, so the alias repair, which reads `pending` records, never takes it up: a write
that failed leaves the document without its alias until an exempt route writes it again
(the org's alias walk, a backfill that runs once, reaches it only while unfinished),
and a deletion that failed leaves the rows the document owned (its alias, and a link a
person or an agent declared on it) live at an address with no document, where a reader
finds a missing document, until a privacy purge of the document or the namespace's
erasure deletes them. A privacy purge of such a document deletes every row the document
owns and keeps the closing extractor's links, their ends and their targets' checks
(`document_purge._KEEPS_CLOSING`), which the catch-up wrote from the change's ledger row
and which hold no text of the document. It keeps the change's record only while that
record is the newest version at the owner when the purge reads the records
(`document_purge._closing_records`): the derivation table keeps one row per address, so
where the document's own record is newer, as a wave of an earlier build writes it, the
purge deletes the change's versions too, and the next catch-up that reads the records
derives the change again rather than read an older version the merge would bring back.
The deletes take only the versions at or below the newest one that read found, so a
record either build writes after it stays: the residue counts the document's, and the
next pass deletes it, and the change's versions too while it is still the newest. Where a
`github` source stores the change's own document in the same namespace, its derive,
its record, a retraction and a purge of that document act on the document's address and
never meet these rows, and the record's source name `code.closing` is no source's key,
so removing a source retracts none of them. The record holds the ledger row's version as
its revision and `closing=<rule digest>` as its digest, written after the rows, so a
failure between them leaves the change behind for the next pass, whose write states
nothing new. The worker's catch-up derives every change whose record does not hold the
row's version and the current digest. The one exception is a live change whose stored
excerpt was cut while its description cannot be read again: derived at its version, it
keeps its links, since deriving it from the excerpt would retract a link found past the
cut. A change derived from its cut excerpt alone, on a pass that cannot read its
description again (no token, a sync the forge refused, a mirror on another host), is
recorded with `text=excerpt` beside the rule digest, and a pass that can read the
description derives it again. A forge's 404 for one pull request reads as one it no
longer holds only after a sync in which the same token read the repository. The
catch-up first compares the ledger's row count and sum of versions with the count and
sum of revisions of the records under the entry's owner prefix and the current digests
(`item_links_read.derivation_totals`), a `text=excerpt` record counting only on a pass
that cannot read descriptions again: when they agree, every row is recorded at its
version, and no row or record is read one by one.

The readers take the code plane's own rows through `owned_ends`, at their stored
authority and of the closing asserter class only, since the extractors' audit governs
only the extractors of knowledge sources. For a caller they add the strong `fixes` links
at the same ends through `node_links` with `authority_terms(scope, "strong")` in the
scope of a links read addressed to the code namespace, the ends kept as stored, so a
`github` source's links count only where the caller reads the item that asserts them.
An end counts when it is the entry repository's change or issue, and a change only when
the namespace's ledger holds it. A source's link that adds an end calls
`degradations.unkeepable()`: the code plane's own links are the same for every reader of
the namespace, a source's only for the callers who read it, so no cache keeps a response
built on one.

### Re-deriving after a profile change

The `knowledge_item_derive` worker (`server/knowledge/app/item_derive.py`) derives a
source's stored items again after its profile changes, from their stored rows, with no
upstream fetch. It runs where the sync runs (`LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED`), once
a minute, and writes nothing until every live replica runs the link writers
(`links_open`). It takes each active source of an active namespace that the server
syncs, a mirrored one included (`governed`), and reads the sources' profiles in one
statement an org (`source_profile.read_org`).

**Laps.** A source's state is a `loom.code_index_state` row where its copies live
(`item_derive:<name>`, or `item_derive:<source id>` for a mirrored source), written
only under the source's turn lease, which every sync turn of the source also holds. A
lap starts (`domain.item_derive.due`):

- as a backfill, when the profile's version passes the version the last lap targeted:
  an apply that changed the profile;
- as a catch-up, while no lap runs, when the class digests this build applies
  (`applied_digests`: `links`, `extractors`, `facets`, `blocks` and `keys`) differ from
  those the last lap targeted: the first lap once the link writers run, a build that
  applies a new class, a new version of a shipped extractor, or the `text` part once
  every replica derives from the text a read serves
  ([rolling upgrade](#rolling-upgrade)).

A lap counts the source's live copies (`total`) and walks them in address order. The
pass takes one page a source a round, round-robin from the source the last pass stopped
at, and starts no page past 80% of its bound
(`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`). A page takes the items that are behind
(`behind`: no record, or one not `current`, of another revision, or not at the target
digests), up to `LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`, from reads of the keys
after the lap's cursor with their revisions and derivation records, no text: the first
as many keys as items it may take, each next four times as many while the reads find too
few, and at most 2,000 keys a page. It derives them again under their claims through the
sync's `catch_up`, which reads each one's stored row under its claim, without the sync's
read of the source's other `pending` records, which the lap's end makes for live items
and the repair for deleted ones too; then it moves the cursor to the last key it
examined (`done`), the last item it took, so a lap where every item is behind reads each
key once. A class a build does not apply is never compared, so builds that apply
different classes do not derive each other's items again. A lap whose target holds a
class a build does not apply is a later build's, and the build takes no page of it:
its walk would pass over the items behind on that class alone, and its end would leave
the later build reading the target as current. Only the build that started the lap
walks and ends it; an apply starts a lap of the build that reads it first.

**Keys.** An item behind on the `keys` class has its stored row read, 50 rows a read.
When its live chunks already hold the keys a write under the profile gives them
(`key_outputs.document_keys`), its derive stamps the `keys` part from that check
(`keys_checked`). Any other is written again through the write path as the sync writes
it (route `internal:source-sync`, `source_class` `imported`, over the version read): its
chunks take the profile's keys, its stored vectors are reused since keys are not
embedded, and the write derives it. A head that moved since the read was derived by the
write that moved it. The rewrite keeps the item's title and text, so a fact citing the
item reads no changed evidence (`citation_state` compares content hashes). A definition
taken from the item is listed as `source_changed`, as after any other write of the same
text such as a reindex, since that rule compares the document's write stamp with the
definition's and a definition stores no content hash to compare instead.

**Failures and the lap's end.** An item whose claim another writer holds, or that the
pass's time left, is tried first at the next pass (`retry`, up to 1,000 addresses). A
pass tries an address once: the walk passes over an address a page of the pass took
from `retry`, and a source takes pages while its `retry` holds addresses the pass has
not tried, so a long list is worked through in one pass. A failure of the store, which
does not answer or is in a state of its own that clears by itself, counts against no
item: it stops the source's page, or leaves the items of the derive's wave and of the
page's waves after it to the next pass. A rewrite that fails in any other way, such as
`too_large`, a required suite's `checks_required` or a statement past its deadline,
counts a failed pass of the item at its revision, and the page goes on. A derive wave
that fails on one item's text is split by `catch_up` down to the item that fails, as
[writing links](#writing-links) says; one that fails past its statement deadline does
not say which item failed, so each of its items is derived again in a wave of its own.
Only a wave of one that fails counts a failed pass of its item. An item that failed a
pass runs in a wave of its own from then on, so it fails no other item's wave again,
and an item a wave derives or retracts keeps no failed pass. Failed passes are kept for
up to 1,000 items; after three an item counts as `unprocessed` under its reason, once,
and the lap tries it no more at that revision, a deleted item's retract included. An
item past either bound is left to the read at the lap's end, which finds every item
still behind; once that read has started, nothing finds the item again, so it counts as
`unprocessed` then, under `busy` or its reason, and each item counts once. While no lap
runs, an item past either bound counts nothing, since the repair and every sync turn
read its `pending` record again. Once the lap has examined the last key and nothing is
left to try again, a read finds the items still behind, up to 1,000, such as those a
sync turn that started before the apply wrote under the old profile, and they are tried
again first. Each such read starts past the last address the one before found, so an
item that stays behind, such as one whose derive fails every time, is tried once more
and never holds the lap open. The lap ends once a read finds fewer than 1,000 and its
items were tried.

**Repair.** An idle source with nothing to try again is checked at most once an hour:
when its highest document version moved since the last read of every record a failed
wave left `pending` started, a new read of them starts, and those records are tried
again first, a deleted item's included, which no read of live items finds. The read
takes 1,000 records a check, each page past the last address of the one before
(`repaired_to`), until a page comes back short, so records the lap gave up on never hide
the ones behind them and are read again only once a document changed. It reads the
records the sync's catch-up sets aside for an hour after a derive that failed alone too,
since the failed passes bound what the pass tries again. A lap's end is no such check,
so the first check after a lap reads them. The failed passes of the addresses a page
spans that it does not find are dropped, since no derive of theirs waits, and so are a
retried address's failed passes at a revision other than its live one: an item the lap
gave up on that a later write derived keeps no entry. Once every replica derives from
the text a read serves ([rolling upgrade](#rolling-upgrade)), an idle source is also
checked for items a build that derives from the stored text derived, as after a rollback
below the gate (`_Page.unstamped`). The check reads, with no FINAL, up to 100 record
versions the source wrote that read `current` without the `text` part, by (version,
address), past the later of where its last page left it and the last lap's start less
an hour; one wave gives its records one version, so the position names the address too.
For the items they name it reads their live keys and newest records, as a lap's page
does, and an item behind there that the lap did not give up on starts a catch-up lap.
Reading from the lap's start finds a record the earlier build wrote while the lap waited
in its end check, before the address that check had read to. A full page with no item
behind, of versions a later one replaced or of items given up on, leaves the next pass
to read past its last; otherwise the next check runs an hour on. The read's PREWHERE
reads the version and source name of each of the namespace's records, and its other
columns only where a record passes. The source name is not in the table's key, and
once the records merge into one part the version bound skips none of them, so each
source's check can read every record of its namespace: S sources of one namespace read
about S times its records an hour. A check that fails waits its hour as one that ended,
and the repair still runs. A settled source costs one state read and its org's profile
read a pass, and at most once an hour its turn lease, a read of its rows, that check,
the repair's check and a state write; it reads no text. The pass's
state read leaves out each state's failed passes and all but the first address to try
again, which decide nothing it reads them for; a page reads its source's rows whole.

**Cancel and resume.** A namespace administrator cancels a running lap, or resumes a
cancelled one, with `derivation` (`cancel` or `resume`) on `knowledge.source.update`,
sent with no other change. The op writes a control row of its own
(`item_derive_control:<name>`, or `item_derive_control:<source id>` for a mirrored
source) with the lap's profile version, the caller and the time, so a state write under
the lease never loses it; the next page applies it, and the answer is the state with it
applied. A cancel with no lap running is refused with `derivation_not_running` (409), a
resume with none cancelled with `derivation_not_cancelled` (409), and both with
`rollout_incomplete` (503) before the gate. A control row of another profile version is
ignored, and an apply after a cancel starts a new lap. A cancel stops the walk, and
until a resume or an apply it also holds the hourly repair and any catch-up a build
that applies a new class would start, since both run only while no lap runs; a sync turn
still derives again each copy it finds behind (`catch_up`). A resume goes on
from the lap's cursor and tries again the items the lap gave up on: it clears their
failed passes and `unprocessed`, and the read at the lap's end starts from the first
address again.

**Answers.** `knowledge.source.list` and `knowledge.source.inspect` answer `derivation`:
the profile version and `state` (`current`, `backfill`, `catch_up` or `cancelled`) to
every caller, and `done`, `total`, `unprocessed` by reason, `started_at` and
`finished_at` where the caller is shown the source's sync counts. They read the state
and control rows in one keyed read an org and apply the stored profile and the control
row as the next page would, so a source reads `backfill` as soon as its apply returns.
An apply that changed a profile answers `derivation` at the new version, and a dry run
answers `backfill`: the classes whose digests change and the live copies a lap would
examine, counted only where the source's sync counts are shown to every reader (0 for a
mirrored source). A pass counts `sources`, `examined`, `derived`, `rewritten`,
`key_texts_read` (the stored rows read to compare their key outputs),
`strip_texts_read` (the stored rows read to strip them again), `unprocessed`, `busy` and
`aliases_written`. A mirrored source's page runs inside its
private diagnostic scope, as its sync turns do: a failure leaves only `SYNC_FAILED`, and
its counts are not the pass's.

**Aliases.** After the source rounds, the pass gives each item that no lap walks and
that holds no lookup alias its alias, one namespace of an org at a time in name order,
2,000 keys a page, under the items' claims (`catch_up_wave`), which read each head
again: an item a source wrote, such as a worker source's copy, is derived, which writes
its alias, and one deleted since is retracted. The copies of a source whose lap the pass
runs are that lap's. A mirror is skipped, since its copies are its sources', and so is a
deactivated namespace, which the namespace removal empties, one deactivated while the
catch-up was under way in it included: that one is checked again once a pass. A
namespace's cursor and its end are an `item_derive_aliases` row under it, which the pass
reads for an org under way alone (the row of the greatest namespace reached), and the
org's row (namespace `''`) holds only whether every namespace is done, the time of its
last repair and the namespace where that repair stopped, never an item's address: a
namespace erasure deletes the rows under that namespace, and the org's row is under
none. Once a namespace is done it is not read
again. A failure of the store stops the page, which the next pass reads again. A wave
that fails in any other way, such as past its statement deadline or on one item's text,
does not say which item failed: its items run again in waves of one, and one that still
fails is passed over and left to the repair through the `pending` record its wave left,
so no item holds the walk in place. At most once an hour an org's repair reads the
records a failed wave left `pending` on items no source wrote, 2,000 a read in key order
past the last read, so versions another part already replaced never hide the records
behind them, and catches up those its keyed record still reads `pending`. A repair that
fails, or that the time or a held claim cuts short, waits its hour as one that ran, so
the org's walk goes on at the next pass. A repair cut short files the last address it
reached on an `item_derive_alias_repair` row under the namespace where it stopped, and
that namespace on the org's row, so the next repair reads on past that address and items
whose waves fail at every check never hold it in place; one that reads to the last
record leaves the next to start from the first. A repair that fails files nothing, so
the next one starts where it did.

## Facets

A source profile's `facets` (`server/knowledge/domain/facets.py`) are rules that read
typed field values of each item, such as a severity, a component or a time to
resolve, from its stored copy. They write no link: the `facets` contributor of the link
writer (`server/knowledge/app/facet_rules.py`) runs beside the link contributors, under
its own class digest, and its rows go to `loom.document_facets`.

**Rules.** A rule names its `id`, the `field` it sets, its `type`, and where its raw
values are read (`rule.kind`):

| Kind        | Raw values                                                                                   |
| ----------- | -------------------------------------------------------------------------------------------- |
| `field`     | the value at a dotted metadata path; a list gives one value a member                         |
| `label_map` | each label of a metadata list that an entry matches, exactly or as a prefix, as its value    |
| `path_map`  | each path of a metadata field or a section's lines, as the entry with the longest prefix     |
| `template`  | the first line under a heading of the first generation whose headings all appear in the text |
| `title_tag` | bracketed tags in the title, mapped by entries or kept as written                            |
| `section`   | the listed headings that appear, or the lines under them, each through an optional pattern   |
| `derived`   | other facets of the item: `duration` between two datetimes, or `first_of` the inputs         |
| `capture`   | an RE2 pattern's matches in the title or the text, outside code; the first by default        |

The non-derived rules run in profile order, then the derived ones, and the first rule
that yields a value wins its field, so a later rule of the same field is a fall-through.
Each raw value is parsed to its type and stored in canonical text, with a typed column
for ordering: `keyword` (at most 256 characters), `enum` (one of the rule's `values`,
matched without case, stored as listed), `number`, `version` (`1.2.3`, its parts kept),
`datetime` (UTC, 1900 to 2299), `duration` (seconds, from a number or ISO 8601),
`boolean`, `person` (a person's entity address) and `address`. A rule with `multi` off
holds its first value and counts each other one it reads as `multi`. Rules are data: the
module holds no label, heading or taxonomy. The rules read the text a read serves, as
every contributor does, so a passage a read leaves out gives no value, and no match
around a value reads it. A value is never read from a passage that text keeps (a hidden
slide or sheet, one a person shows to agents), nor by a `capture` rule from a fenced
block or an inline code span of the text, and a heading inside a hidden passage opens no
section. A derive reads the text, its sections and its code only for the rules that
read them, so a profile of metadata and title rules makes no pass over the text. A
derived value's explain names the explain of each value it was computed from
(`sources`): the one value `first_of` copied, or the two a `duration` spans, and for a
derived input the sources it names, so each source is a title, a metadata path or a text
span. A value's span, and each text span its sources name, is stored as offsets into the
stored text (`hidden_text.stored_span`), where `knowledge.get` places it and judges it
against the passages its answer leaves out. No value is read across the place a passage
was cut out (`FacetInput.joins`): its stored span would cover the passage, which no such
answer serves, so the derive, the dry run and the read all leave it out.

**Drops.** A raw value that is not stored is counted under its rule and reason:
`empty`, `too_long` (a keyword, person or address past 256 characters), `enum_unknown`,
`type_invalid`, `out_of_range`, `contact_dropped` (a person or address that holds a
contact, plain or percent-encoded), `multi`, `cap` (past
`LOOM_KNOWLEDGE_FACETS_PER_ITEM_MAX`, 64 by default, in profile order, and a value of a
rule past as many distinct ones as that bound, all the rule could keep, counted each
time the rule reads it and never held; a repeat of a held value is no drop),
`pattern_unloadable` and `code_unknown` (a `capture` match in the text past the point
where the scan for code stopped at its bound of 10,000 marks, so whether it lies in code
is not known).
An item no generation of a template rule matched counts `template_unmatched`. An item's
derivation record counts `facet:<reason>`, and a stored rule of a kind this build does
not read counts `facet:rule_unknown` on each record; the sync state answers
`facets_written`, `facets_dropped` and `facet_rules`, each rule's `written`, `dropped`
and `unmatched` over the last pass.

**Checks.** An apply or a dry run refuses (422 `VALIDATION_FAILED`) more rules than
`LOOM_KNOWLEDGE_FACET_RULES_PER_SOURCE_MAX` (256; `facet_rules_max`), counting the
stored rules of a kind this build does not read, a rule that takes the id of one of
those (`facet_id_unread`), an enum without values (`facet_enum_values`), a derived rule
whose input no rule before it sets, or a `duration` that does not read two datetime
fields (`facet_derived_input`), a pattern RE2 refuses (`facet_pattern`), and a field two
rules declare with two types (`facet_field_type`). Each rule is a `facet` row of the
profile (`p_facet_<id>`), its JSON without defaults and its position. A row of a kind
this build does not read is kept across an apply at its place among the rules this
build reads: a stored rule stays on its side of it unless the change puts it past a
stored rule on the other side, a new rule joins the stored rule after it, and the row
moves only when a rule before it takes its position. A later build so reads every rule
in its order. The patterns compile once per facet digest, and a path map's lookup is
built with them.

**Writes.** The `facets` class digest covers `trust` and the `facets` rules of every
kind but `block`, `stack_signature` and `dictionary`, which the `blocks` class covers,
and is empty with no such rule, so a source without facets starts no lap. A derive reads
each owner's live facet values in one keyed read of `loom.document_facet_items` and
replaces them by the wanted ones (`facet_diff`, keyed `(field, value)`): a new value is
inserted, one whose type, rule, explain, source or writer changed is written again past
its version, and a live value no longer wanted is tombstoned with its owner's identity
kept. The revision is not compared, so an unchanged item writes nothing at any revision.
A value written by a stored rule of a kind this build does not read is a later build's,
and a derive keeps it; a build whose derive runs no facets contributor reads and writes
no facet row. The rows go to `loom.document_facets` only; the view fills the item-keyed
table. An item's deletion, a source's removal and a profile with no facet rule tombstone
the values it holds, and a pushed item and a declaration item write none.

**Reads.** `knowledge.get` answers `facets` for a live item a source's sync wrote, as
the derive tells (its writer and its source tags), by field, each field's values sorted,
at most `LOOM_KNOWLEDGE_FACETS_PER_ITEM_MAX`, in one keyed read beside its other reads,
so a mirrored copy's facets are served exactly when its text is. With
`explain: "facets"` it answers `facet_explain`: each value's rule, input
(`metadata.<path>`, `title`, `text` or `derived`), the map entry, template generation
or derived inputs, and, when the value was read from the revision served, its span and
up to 160 characters of the served text there. A value was read from the revision
served when it was written at it, or written before it and given again unchanged by a
derive of it whose record read every stored rule. A value of a later revision than the
one served, which a derive may write after the item's read, has neither span nor
excerpt. A text span is an offset into the text the answer serves, so it counts no
passage the answer leaves out.

Facet values follow the text cut. An answer that leaves part of the stored text out (a
hidden passage, and with `machine_authored: "exclude"` a bot's or agent's turn, or the
whole text of a document a machine wrote) serves no value read from that part, in
`facets` or in `facet_explain`. A value read from the text is served only when it was
read from the revision served at a span that no left-out passage overlaps, so a value
of an earlier revision that no derive of the served one gave is left out, as after a
failed derive that waits for the sync's catch-up. A value read from the title or the
metadata is served, as the title and the metadata are, and an input this build does not
know is left out. A derived value is served only when each of its `sources` would be,
judged at the derived value's revision: a derive reads both from one text and writes
the derived value again when a source's explain changes. So a copy is judged by the
value it copied, whether or not the read holds that value's row (the read's limit, or
the cap applied after the derive copied it, can leave it out). A derived value that
names no sources, written by an earlier build, is left out. A read that leaves nothing
out serves every live value, one of an earlier revision too until the derive of the
served one replaces it.

An explaining read reads the item's derivation record first, then the values, each with
sequential consistency: a derive writes its facet rows before its record, so the values
hold every row of the derive the record names. So does a read whose answer may leave
text out, as known before the values are read: one that leaves a hidden passage out,
and with `exclude` one of a meeting or chat or of a document a machine wrote. Any other
read, `exclude` of a document a person wrote among them, is one plain read of the
values. A failed read leaves `facets` and `facet_explain` out and names `facets_unread`
in `degraded`. The dashboard shows them beside an item's properties.

**Filters and counts.** A search's `facets`
([the feature](../features/knowledge.md#facets)) are resolved before it reads: each field
against the fields the active sources of its namespaces declare, those its `sources` and
`kinds` select when it sends them (`source_rules.declared_facets`, one read of the
profile rows), each value parsed into the stored texts it matches under every declared
type, and each range bound into the typed column it compares
(`facet_counts.range_column`). The resolved predicates join the request's document set
(`DocSetFilter.facets`), so `docset_sql` adds one term to every leg's statement:
`(namespace, source_uri) IN` the live rows of `loom.document_facets` that match. No leg
reads facets any other way. `search.query` resolves them while it plans, before any
section runs, so a refusal answers the call. An `insights.query` document set resolves
its own `facets` the same way while its fields are checked, and its reads take the
predicates as a search ordered by date does. A hit's own values, when `fields` names
`facets`, come from one read of `loom.document_facet_items` keyed by the page's stored
addresses, beside the page's other reads.

`facet_counts` runs one statement beside the ranked search
(`document_facets.counts`), started before the embedding and joined after the hits
render. Its count set is the knowledge leg's own chunk WHERE (`search._where`) under the
filters-only query, so the copy-freshness hold, the label scope, the tags, the dates, the
literals and the facet terms all apply, and no ranking input moves it. The statement
scans `loom.document_facets` once for the asked fields, keeps the rows whose item is in
the count set, counts each value's distinct items (`uniqExactState` over the item key),
sums each field's totals in window functions, keeps the first `values` per field
(`LIMIT BY`), and adds one row of the count set's distinct items. An item's key is its
namespace and address; a mirrored copy's is its home namespace and address without the
`#<source id>` suffix, so a copy held in two mirrors counts once.

A mirrored copy joins the count set only when its access list is admitted. The mirrors'
copies are grouped by mirror, source and access-list hash, the largest groups first, at
most `knowledge_facet_count_access_lists_max` plus one
(`document_facets.mirror_groups`), and a group counts when it holds one list, the
reader's plan admits that list (`ReadPlan.admits`), and, under the Postgres authority,
the source's committed head still carries it. The admitted hashes become a term of the
count set. The hash covers the whole stored list, the time a worker read it upstream
(`checked_at`) included, so copies that name the same readers but were read at different
times are separate groups. That time is part of the admission: a worker's list admits
only while it was read within its source's bound, so two such copies can be judged
differently, and one group for both would either admit a stale copy or leave out a fresh
one. The cost is more groups when lists are read again often. A group past the bound, or
one with two lists under a hash, is left out with the leg `facet_counts` `partial`
(`access_lists`); a plan that failed or could not read
its sources admits none (`sources_unread`). The lists are judged 256 at a time, and those
not yet judged when the search comes within the reserve of its cut are left out with the
leg `partial` (`deadline`). A failed counts read answers the leg
`unavailable` and leaves the hits as they are; a failed ranked search cancels the counts
and waits for them to end. Under a caller that cuts the search at a deadline
(`search.query`'s sections, `cut_deadline`), counts still running a reserve before the
cut are cancelled and answer the leg `cut_off` (`deadline`), so the hits are served
before the section is cut.

The counts add no time to the answer when they end before the hits render. With
mirrored copies in scope, both share the request's one access plan (`ReadPlan`), which
runs one check at a time, in the order they wait. A copy check of the ranked legs then
waits for one batch of lists at most, and each batch makes one directory read per
distinct list owner.

**Dry run.** A profile dry run lists each sampled item's facet values under the change,
added and removed first, at most 50 an item, with the totals `facets_added`,
`facets_removed`, `facets_unchanged` and `facets_dropped`, and drops by
`facet:<rule id>:<reason>`. `facets_dropped` counts the values dropped, as the sync does:
a template that matched no generation is listed among an item's drops
(`template_unmatched`) and drops no value. It writes nothing, and reads each item as a
write's derive does (`item_links_write.served_text`), so it lists the values the write
gives, but for those of a block written as an HTML comment, which the write reads from
the stored text ([machine blocks](#machine-blocks-and-boilerplate)).

## Machine blocks and boilerplate

A profile's `blocks` (`server/knowledge/domain/machine_blocks.py`) read machine blocks
from an item's stored text: a fenced block whose info string's first word is a rule's
marker, or an HTML comment whose first word is it, in one pass over the lines that
skips every other fence. A body parses as `kv`, YAML (depth 3, no anchors) or a JSON
object, at most 8 KiB, to the rule's declared keys; a repeated declared key or a nested
value of one is `block_malformed`, and undeclared keys are not read. A `kv` line of an
undeclared key is skipped, while a YAML or JSON body parses whole: a repeated key
anywhere in it is `block_malformed`, as are a YAML anchor and YAML nested past depth 3.
A fenced block in a passage the text hides is not read; a block written as an HTML
comment, which the text hides by its form, is, unless it overlaps a passage hidden for
another reason, such as invisible text (`machine_blocks._in_hidden`): the stored spans
merge overlapping passages into one named by a held secret's placeholder among them, else
by the first (`hidden_text.merged`), so only a comment passage that lies within the block
is its own. An ingested file's screen marks the whole block that holds a comment
(`screening._block_mark`), so there a comment block is read only when its block is the
comment alone. The screen ends a comment at `-->` alone, so a block closed
by `--!>` lies in a span that runs past it and is not read. A block's author is the turn
that holds it, by its participant's name, email, store id and upstream id, or the item's
author by name without a turn map; in a discussion with no map (its write deferred) no
block has a known author, so none is trusted. The derive reads the maps in one statement
a wave for the discussions whose profile has a block rule, with sequential consistency,
since a write's derive runs right after the write stored its map. Each `authors` entry
matches only the author's key of its own kind: one holding `@` the email,
`name:<display name>` the name, any other the ids. A display name is free text its holder
sets, so it never passes for a listed email or id; a trust entry's `author` is tried
against the keys the entries matched. The explained and previewed author is the name or
else an id, never one that holds a contact. Per rule, the last valid block by a listed
author sets facets (a `block` facet rule), and links come from it or else from the last
valid block by anyone.

The `blocks` contributor states each identifier a field's extractor accepts in its
values as a `declared` link, asserted as `block:<source>/<id>@<version>` and owned by the
`blocks` class, whose digest covers `blocks`, `boilerplate`, the `block`,
`stack_signature` and `dictionary` facet rules and `trust`. A link is strong
only when the block's author is listed and a trust entry matches `block:<id>`; every
other block link carries the `lead` ceiling, so settling the relation's authority class
does not lift it. The item's record counts `block_malformed`, `block_invalid` (a
missing required key or a value outside its `enums`), `block_untrusted` and
`block_scan_capped`; the sync state keeps the last 20 blocks a turn ignored as
`block_issues`, each with its specific reason (`block_malformed`,
`block_missing_required`, `block_invalid_enum` or `block_untrusted`). A dictionary
lookup that fails raises before anything is written, so the wave is tried again.

A `stack_signature` facet rule hashes the first frames of a section or a fenced block,
each normalised by one linear scan. A line a passage was cut out of is no frame. The
value's span runs from the first frame line read to the last, so a passage cut out
between them gives no value, and one cut out elsewhere in the section leaves it. A
`dictionary` facet rule names the codes another field holds through a dataset stored in
the source's registration namespace: after the contributors return, the derive asks
`facet_dictionaries.lookup_many` once a namespace for every code of the wave, one
catalog read and one keyed read of the served snapshot's rows per dataset
(`SELECT ... ORDER BY row_id LIMIT 1 BY k`, so a code two rows hold takes the first
name, a row whose name cell is empty passed over, its slot columns sent as `Identifier`
parameters), both cached a minute. A dataset with no served snapshot is not cached, so
the next apply or wave after its ingest reads it.

A profile's `boilerplate` rules run in the sync's `write_document`, before the upsert
input is built: the stored text holds none of it, hidden passages and the turn map are
carried onto what is left, and a description the caller gives is stripped by the same
rules. A heading rule removes the heading's section with the deeper sections under it. A
fresh read with no revision to compare strips the upstream text the same way before it
compares hashes (`source_profile.strip_text`). The write records `stripped_by`, each rule
that removed text as `<id>@<8 hex of the rule>`, and `strip_profile`, the digest of the
strip rules run. After a change, the catch-up strips a copy the sync wrote again from its
stored text when the current rules hold every entry of its `stripped_by`, and writes it
through the write path over the version it read, so its write derives it; its description
is taken again from the stripped text when the stored one was the text's, else stripped
by the rules. A copy whose head or row another writer wrote is left as it is
(`item_links_write.written_by_source`). A thread's turn map is read with sequential
consistency, so a copy a sync wrote a moment ago is written again with its map. A copy
behind on its key outputs too is stripped again before its keys are read, a text batch at
a time, and that write keys its chunks. The re-strips of one backfill page share one
record of the copies they wrote, kept, left for a later turn or left as they are, so no
copy's text is read for a re-strip twice in a page. A copy whose stripped text a required
regression suite holds, or the write path refuses, keeps its stored text and is derived
from it; the backfill counts it `checks_required` or under the refusal's reason once the
copy is derived. A program's own error keeps the copy the same way and is recorded as a
failure of the pass. A write that a later try may pass (`copy_rewrite.passes_later`: a
statement past its deadline, or a dependency that did not answer, such as the embedder or
the legal holds) neither keeps nor derives the copy: the re-strip counts its links
deferred and marks its record `pending` (`item_links_write.defer_links`), so the sync's
catch-up of every source kind strips it at a later turn, whatever its listing marks, and
the backfill counts a failed pass of it, as of a failed key rewrite. The failure is
charged to the copy, as a background pass charges one, unless the dependency it names is
confirmed down (`dependency_checks.down`, each dependency asked once a call): a charged
copy's record counts it failed alone, so the catch-up leaves it for `FAILED_RETRY_S`
rather than strip it again at every turn. A store that does not answer
(`ch_errors.store_wide`) is not such a failure: the re-strip raises it, which stops the
turn's catch-up waves or the backfill's page, and a later turn or pass tries those copies
again with no failed pass counted. A copy one of whose rules is gone or changed lacks
text the rules now keep: the listing of every source kind, mirrored or not, marks it as
it reads the stored copies (`source_sync.mark_refetch`, `boilerplate_refetch`), the sync
fetches it again at its revision when a listing names it, and the backfill counts it
`refetch_pending` once a page settles it: from the heads its wave reads, once the wave is
derived, or from the row the key step read, once its key rewrite lands. A copy of a wave
that fails is counted at the pass that derives it, or under the wave's error once the lap
gives it up.

A profile dry run lists the blocks and strips of each sampled item as a read serves its
text (`source_profile._as_served`): a passage a read leaves out, such as a block written
as an HTML comment no person showed to agents, gives no block or strip, and a strip's
characters count in that text.

A build that predates block and strip rules skips their rows, reads no block and strips
nothing; its derivation records hold no `blocks` digest, so a later build derives those
items again and strips the copies it wrote, which name no `strip_profile`.

## Target checks

The `link_target_check` worker (`server/knowledge/app/link_checks.py`) keeps one row in
`loom.link_target_checks` (migration 381) for each link a source's item asserts, keyed
as the link is, under the name of the source that wrote the item
(`item_derivations.source_name`). The row copies the link's identity tuple and holds the
target's canonical address, its scheme and container, a `state` and when it was
checked:

| State          | Meaning                                                                                        |
| -------------- | ---------------------------------------------------------------------------------------------- |
| `resolved`     | a stored document or a live entity record answers the target                                   |
| `unresolved`   | nothing answers it                                                                             |
| `unresolvable` | its scheme is one the source declares in `profile.unresolvable_schemes`; it is never looked up |

A link an agent or a person asserted, a link to a person entity and a link of an item no
source wrote get no row, and neither does an item of a reserved namespace: the worker
walks only the namespaces of active sources read in their own namespace.

**Holders.** A target resolves where a live head answers its address: an item through a
live alias of its key (8 aliases a key at most, those of ordinary namespaces first) or a
stored form of the address in the link's own namespace, an entity through a live record
of its kind (`item_links_read.resolve_keys`). That lookup
has no reach filter, since only the worker calls it and its answer never reaches a
caller. `holders` names at most 16 ordinary namespaces that hold the target, and
`mirrored` says a mirror or another reserved namespace holds it, which a row never
names.

**Schemes.** A scheme is the address's lower-cased scheme, with or without `//`
(`legacy` for `legacy://app/42` and `legacy:42`), `entity` for an entity address, and
`https://<host>` for a web address, whichever of `http` and `https` it names, so a
single site can be declared. The container is the address up to its last `/`. A declared
value is stored that way: lower-cased, a trailing `:` or `://` dropped, sorted and each
once; a bare `http` or `https` and anything else that is not a scheme or a site is
refused (422 `bad_scheme`, naming the value's path). An add that declares schemes, or an
update that changes them to a non-empty list, is refused 503 `rollout_incomplete` until
every live replica runs migration 381, and an empty list leaves a profile's digest and
row as they were.

**The pass.** Each pass gives the namespaces, from where the last one stopped, at most 50
pages between them, and each namespace a turn. A page is one read with the lookup of up
to 1,000 of its rows; each further batch of lookups a read needs is a page of its own,
which starts only while the turn has one left, so a read cut short keeps its step's
cursor before it (the tail's after the last batch written). The steps of a turn:

1. the recheck rotation, first for a quarter of the turn: the current check rows in key
   order, the `unresolved` ones checked more than 15 minutes ago looked up again. A
   rotation that finished a lap less than 15 minutes ago rests, so a namespace with
   nothing new costs one page;
2. when a source's declared schemes changed, a walk of that source's rows: rows in a
   newly declared scheme become `unresolvable` with no lookup, and rows whose scheme is
   no longer declared are looked up. The walk resumes from its key in the next turn. A
   change of the declared schemes while it runs, back to the ones last applied included,
   starts it again over the sources it covered and those whose schemes changed;
3. the new links. A namespace's first visit walks the live links it already holds in
   key order, 1,000 a page; after it, the raw link versions are read in version order
   from where the walk began, 10,000 a page, through the `version` index of
   `item_links`. A version younger than 5 minutes waits for a later pass, so a write that
   lands late never falls behind the cursor. A retracted link's row becomes a tombstone;
4. the rotation again, with what steps 2 and 3 left, one lap a turn at most.

Every key-order page binds its cursor column by column and reads one thread in blocks of
its size, so it reads a small multiple of its size however large the namespace is. Every
page, and a turn's read of its cursor and fence, reads with sequential consistency. The
new-links cursors are high-water marks, so a page a replica behind a link write answered
would leave that link behind them. A check row is written at the version of the link
row it checks, so a link's rows stand in the link's own order whatever clock each
insert meets, a retraction's tombstone above the row it retracts. The rotation and the
walk of step 2 rewrite each row they read at the version read: the rewrite wins over
that row as the later insert of the tie, and the row of any later link version, a
retracted link's tombstone among them, wins over the rewrite, so an older replica's
answer cannot bring that row back. Each step's cursor is written after its page's insert
and fence, so a pass cut anywhere reads that page again and writes the same rows. A
new-links page's rows are counted once its cursor is written, so a turn tried again
counts none twice.

**Resolved rows are not rechecked.** A target removed after its link resolved stays
`resolved` until the link is written again: a lap over every resolved row would cost a
lookup per link.

**Erasure fence.** A turn reads nothing but a fence a cut turn left (below) while an
erasure that reaches its namespace is open: the namespace's own, any user erasure of the
org, and a speaker erasure whose entity step reaches the namespace, every namespace
under an org-wide confirmation and the stored scope's, with the mirrors it includes,
under a namespace admin's (`scopes.may_cover_links`). A page that read before an erasure
began or ended deletes, after its insert, the rows whose link `item_links` no longer
holds, and ends the turn with its cursor where it was. The delete counts as done once
every active replica applied it, so a replica that is down holds back no turn. A page
with nothing to write ends it the same way, so no cursor is written while such an
erasure runs. The keys of a page's rows are written to the namespace's fence row in one
write before its first insert, and cleared at the end of the turn. The row names each
item, asserter and relation once, with the two key numbers of each of its links, about
45 bytes a link. A turn cut between an insert and its check, by a failed statement or a
stopped process, leaves them there, and the namespace's next turn, an attempt in the
same pass included, first deletes the rows of those keys whose link is gone.

**Cursors.** The worker keeps a namespace's cursor and its fence in two
`loom.code_index_state` rows of the state namespace `link_target_check`, keyed by the
org and namespace as JSON. The cursor names the key of the last row each step read, an
item address among it. A namespace erasure deletes both rows of the namespace in its
`item_links.delete` step, and an org deletion every one of the org's. A user erasure, a
privacy purge and a hold release leave them as they are: each step's position stays the
key of the last row it read until its next page moves it, and the fence holds keys only
within the turn that wrote them, or until the next turn finishes it.

**Rollout.** The worker writes no row until every live replica runs migration 381: an
earlier build's erasure has no step for the table. A rollback to such a build leaves the
rows unread and unerased, so the table and the worker's cursors are deleted around it
([upgrades](../operations/upgrades.md), [rolling upgrades](rolling-upgrades.md) rule 751).
The worker reports `resolved`, `unresolved`, `unresolvable_skipped`, `rechecked`,
`retracted`, `failed` and `namespaces` on its status row, with the namespaces an open
erasure or an unreadable profile held back, the rows the fence withdrew and the pages
used in its outcome, and the metrics `loom.link_target_checks` and
`loom.links.unresolved_ratio` ([telemetry](../features/observability/telemetry.md)).

## Coverage: unresolved references

`knowledge.source.list` with `unresolved: true` gives a namespace admin each source's
report of the links its items assert whose target the admin cannot read
(`link_checks.fill_unresolved`, statements in `server/knowledge/store/link_checks.py`):

| Field          | Meaning                                                                                                                                      |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `links`        | the source's links the worker has checked                                                                                                    |
| `unresolved`   | those whose target no namespace the admin reads holds                                                                                        |
| `unresolvable` | those in a scheme the source declares unresolvable, counted apart and never looked up                                                        |
| `groups`       | by relation, scheme and container, the most unresolved first, 50 at most, each with its counts                                               |
| `truncated`    | the source has more groups than `groups` lists; the totals count them all                                                                    |
| `checked_at`   | when the worker last ended a recheck lap of the namespace; null before its first turn of the namespace and for a source with no checked link |
| `complete`     | false while the worker's first walk of the namespace's links runs                                                                            |

**Reach.** A target counts as resolved only when a namespace the admin reads holds it. The
holder namespaces any check row of the namespace names, 1,000 at most, and the admin's
own namespace are each judged once with the admin's viewer grant; a grant that cannot be
verified counts as unread and is noted `identity: unresolved_reach_unverified`. A target
held only outside the admin's reach counts as unresolved, and so does one only a mirror
or another reserved namespace holds, since a check row never names those. The report
names nothing of the holding item: no title, no namespace, no address but the link's own.

**Samples.** A group lists up to `knowledge_unresolved_samples_max` distinct target
addresses of its unresolved links (20 by default, 0 to 200, 0 for none), sorted. Five
links to one missing item count 5 and give one sample. Each sample is an address a link
in the admin's own namespace names. A group with more than 200 distinct unresolved
addresses lists some of them, sorted, and can list others on the next read.

**Freshness.** The report reads the check rows as the worker last wrote them: an
unresolved target found later leaves the report when the recheck rotation next reaches
it, and a link written after the first walk appears within a pass or so. A target removed
after its link resolved counts again only when that link is next written. `complete` and
`checked_at` read the worker's cursor of the namespace on every list, so `complete` turns
true on the first list after the first walk ends; while it is false, links not checked
yet are in no count and an empty report does not mean every link resolves. `checked_at`
is the end of the rotation's last lap, the same for every source and every caller: the
check time of a row moves only when the row is looked up again, which happens to a target
no namespace holds and never to one held only outside the admin's reach, so the report
reads no row's own. The worker's first turn of a namespace rotates before it walks, over
no check row, so that lap ends at once: until the next lap ends, at least 15 minutes
later, `checked_at` predates every check the counts hold. The holder namespaces are cached
a minute per namespace for every caller. The report is cached a minute per namespace, set
of sources, set of readable namespaces, sample count, `complete` and `checked_at`, each
read before the report: two admins with different reach never share an answer, and counts
read before the first walk or a lap ended are never served as complete or with that lap's
time. Lists that miss the cache with the same key at once share one read.

**Who sees it.** A caller who is not a namespace admin gets the plain list, with no
`unresolved` key on any entry, and the answer's `applied` names the field
(`{field: "unresolved", requested: true, served: false, reason: "admin_only"}`); that
costs one admin check. A mirrored source has no check rows and no report. A server a
release behind answers the plain list and names `unresolved` in `ignored_args`, which the
SDKs raise as their not-applied error.

## Erasure

The census lists all nine tables, so the residue check reads each one
(`server/erasure/store/census.py`). Their steps are in
`server/erasure/store/steps_item_links.py`:

| Step                     | Tables                                                                                          |
| ------------------------ | ----------------------------------------------------------------------------------------------- |
| `item_links.delete`      | `item_link_ends`, `item_links`, `link_target_checks`, `address_alias_owners`, `address_aliases` |
| `document_facets.delete` | `document_facet_items`, `document_facets`, `item_derivations`                                   |
| `link_audits.delete`     | `link_audit_labels`                                                                             |

A namespace erasure deletes every row of the namespace, and every audit sample of its
sources and of its items. A user erasure deletes by whole key: every version of each key
holding a row the user wrote, a link end, alias or person facet value at the user's
person entity, a `person:` assertion the user made (whoever owns it), or an audit sample
the user labelled or that ends at the user's person entity. Deleting only the versions the
user wrote would let a read of the newest version serve an older one again. A key list is
read from both tables of a pair, so a run that stopped between two deletes finds what it
left on the retry. A link's check row goes with the link, after it in each key chunk, and
its keys are read from the check table too, so a run that stopped between the two finds
it. Another item's link that names an erased address stays, since that item's own text
states it, unless it is a mention of one of the person's entity addresses, which the
entity step deletes (below). A decision's lineage rows are `item_links` and
`item_link_ends` rows its address owns: the namespace step reaches them in the decision's
collection or in its mirror, and the user step by the `user_id` of the writer that stated
them.

A person erasure (a `speaker` scope) binds none of these steps. Its rewrite of a
source's item is a write of the item, which derives it again from the rewritten text, so
a link only the removed turns stated is tombstoned. Its `speaker.purge_versions` purge
then reaches the tables as any privacy purge does (below): a removed document's rows go
from all nine, and below each rewritten head the keys its owner no longer asserts. The
person's link ends, aliases, person facet values and `person:` assertions go in a
`user_id` erasure of the person.

Both erasures of a person also run the entity step (`entity.erase_person` in a user
saga, `speaker.entities` in a speaker saga; `server/erasure/store/steps_entities.py`),
which plans from the person's entity records
([entity identity](entity-identity.md#erasure)). By address key, it deletes every
mention link (`relation = 'mentions'`) to one of the person's entity addresses that no
record outside the plan holds: their record addresses, the declared and lookup alias
addresses their records own, and the mention addresses a `same` decision tied to them.
Both end rows go, then the link row and its check row. It deletes the entity alias rows
(`entity:` canonical addresses) that the person's records and decisions own, or that are
keyed by one of their addresses in the namespace where it is theirs, by whole key from
both alias tables. Its reach is every namespace of the org for a user erasure and for a
speaker erasure an org admin confirmed, and the stored scope's namespaces and included
mirrors for one a namespace admin confirmed. These rows carry `user_id` `-`, so no user
predicate of the census matches them: the step counts what it left before it deletes the
records, and a speaker erasure's residue plans again and counts them. The step binds no
legal hold: a held document's mention links of the person go too.

A legal hold keeps a held owner's rows. A link, check or alias row belongs to the item
that asserts it, so its hold kind is `owner_doc`, which names the row by
`cityHash64(namespace, owner_uri)`; the facet and derivation tables use `doc`
([legal holds](legal-holds.md)). The held addresses of a scope are read from the
owner-keyed tables too, so the release runner deletes their rows once the hold ends. The
end, alias and facet tables that hold the same rows in another order are read through
them: their sort keys put an address key or a field before the owner, and every delete
reaches the owner-keyed table last, so a stopped run leaves its rows there.

A privacy purge (`server/knowledge/store/document_purge.py`) deletes every row a whole
address owns in all nine tables. Below a live head's revision it keeps the derivation
record and the keys the live text still asserts, and deletes every version of each link,
alias and facet value whose newest version is a tombstone, the end, check and alias
copies first, then the owner-keyed table, each key bound by the newest version the read
saw, which a check row shares with the link version it checks.
A link tombstone is therefore no durable change event. Audit samples go below the floor
of the item they sample.

## Rolling upgrade

A build that writes links must know that every live process can retract and alias what
it stores, so link writes wait for migration 324 (`LINK_WRITE_MIGRATION`), which holds no
statement: every live replica reports it before the first row is written
(`item_links_write.links_open`, whose answer each process keeps 30 seconds). Until then a
derive writes nothing, and `assert_links` and `assert_aliases` refuse
`rollout_incomplete` (503, retryable). A deletion, a source's removal and a move touch
only rows that exist, so they run whenever a row may: while the kept answer reads closed
they read the fleet again (`may_hold_rows`), and a replica whose answer lags the gate's
opening never leaves live a row another replica wrote. A build that has only migration
317 reads and writes no row. A build that serves `links` reads the tables once every live
replica runs migration 317, and answers an empty graph before then. It waits for the
tables, not for the writers' migration 324: no row exists before 324 is on every live
replica, and after a rollback below 324 the rows already written are still read. The
census, the erasure steps and the purge already cover the tables, so a row a later build
writes is erased by this one ([rule 602](rolling-upgrades.md#the-rules)). A build that
predates `links` names the field in `ignored_args` and answers no graph.

A build whose derive reads the text a read serves stamps a `text` part on every
derivation record it writes (`text=served`), whatever its gate reads, and reads a record
without one as behind only once every live replica runs migration 386
(`SERVED_TEXT_MIGRATION`), which holds no statement (`item_links_write.served_open`,
whose answer each process keeps 30 seconds). To an earlier build the part is a class
outside its digests: it does not compare it, and a record it writes holds none. Until
the gate opens neither build marks the other's records behind, and a derive the earlier
build runs can still link, mention or give a facet value from what a hidden passage
states. Once the gate opens, every item the earlier build derived reads behind, and the
`knowledge_item_derive` pass starts a catch-up lap of every source, which derives each
of them again
([re-deriving after a profile change](#re-deriving-after-a-profile-change)); a sync turn
of a source whose turns compare their copies ([writing links](#writing-links)) derives
the copies it lists first, up to 2,000 a turn. Each derive retracts what a passage gave,
which no read filters, since a link row holds no offset that would tell which text it
came from. A process whose answer still reads closed compares no `text` part and takes
no page of a lap that targets one. Chunk keys are not keyed again: the earlier build's
key step dropped every match whose span overlaps a passage, so no key holds a passage's
text, and an item takes this build's keys at its next write. After a rollback below the
gate the earlier build ignores the parts already stamped, and a record it writes holds
none. A lap waits through the rollback, as no build takes a page of it, and once the
gate reopens it goes on with its target, which holds the part, so the profile check
starts no lap. The check of each idle source
([re-deriving after a profile change](#re-deriving-after-a-profile-change)) reads the
source's record versions written since its last read or the last lap's start, finds
such an item and starts a catch-up lap, which derives each of them again; a sync turn
of a source whose turns compare their copies may derive one first. A source whose lap a
namespace administrator cancelled starts no catch-up lap: its items are derived again
once the lap resumes or the profile changes ([rule 762](rolling-upgrades.md#the-rules)).

A shipped extractor's version is part of every build's `extractors` digest and of the
`extractor:<source key>/<id>@<version>` asserter it writes, and each build owns every
`extractor:` asserter. Two builds that ship different versions of one default would
each tombstone the other's links of that default and read the other's records as
behind on `extractors`, so the copies of every source that names it would be derived
again at each turn until the roll ended, 2,000 copies a turn per source. A build that
does not run a rule a profile names, a default it does not ship or an inline rule a
later build's looser compile bound admits, holds every version of that rule's asserter,
so it undoes none of the other build's links. An inline rule is digested alike by both
builds, so its copies are not derived again; a default this build does not ship is left
out of its digest, so a profile naming a new default reads behind on both builds and
its copies are derived again at each turn the same way. So a change to a shipped rule's
version and a new shipped rule each ship with a fleet gate, as a migration marker gates
the link writers, under which a build runs the change only once every live replica
ships it. Every shipped rule is at version 1, and no such gate exists yet.

A build that reads facet rules but not the `block`, `stack_signature` and `dictionary`
kinds keeps a rule of those kinds as stored, with the live values it wrote, and runs the
others. The `blocks` class, which that build does not know, digests those kinds, so both
builds digest `facets` alike: it reads a later build's derivation records as current,
and its own derive of an item writes a record with no `blocks` digest, which the later
build derives once.

A build that predates facets writes no facet row and retracts none. Its derivation
records hold no `facets` digest, so once every replica runs a build with facets, each
item such a build derived is behind and derived again. An item's deletion it runs
leaves the item's facet values live, which no read serves: `knowledge.get` reads facets
only for a live item. A person's edit of a synced item it runs leaves them live too,
and no read serves them either: `knowledge.get` reads facets only for an item a
source's sync wrote, as the derive tells. A source's removal it runs with
`delete_documents: false` marks the items' records `retracted` and leaves their facet
values live, and `knowledge.get` serves them with the documents it keeps: the source is
gone, so no removal by this build selects those items again. A later write of the
address or a purge replaces or removes these residues, and so does this build's
deletion of a kept document. Such a build names `explain` in `ignored_args` and answers
neither `facets` nor `facet_explain`: the dashboard then lists no facets, or says that
the server does not explain them. A build that predates facet filters and counts names
`facets`, `facet_counts` and `facet_values` in `ignored_args` and answers the search
unfiltered, without counts; the SDKs raise their not-applied error and the dashboard
says that not every filter was applied. The filters and counts read only tables every
build of this schema holds.

A build that predates the decision relations knows none of the four names: it refuses a
link under one as `relation_unknown` unless the namespace registered the name. A relation
registration it accepts under one, with relation fields or a derived rule, is ignored by
a later build's link registry, which lists it as shadowed; a memory verb registration is
not shadowed and serves memory extraction alone. Its reads drop decision ends, and a
later build's read serves no row of the four names but a lineage one, so nothing another
writer stores under them is served.
Its `namespace.list_ontology` answers without `reserved` and `shadowed`, which the
dashboard reads as false. No table or column changes.

A rollback below migration 324 after rows were written leaves a gap. While any live
replica is behind, `may_hold_rows` reads closed, so a deletion, a source's removal or a
move retracts nothing, and the earlier build retracts nothing either. The rows those
owners held stay live after the roll-forward: a removed source's records still read
`current`, and nothing revisits a deleted address. A later write of the address replaces
the set its writer owns, and a privacy purge of the address removes every row it owns.

A build that reads links at depth 1 alone serves a deeper `depth` at depth 1, names it
in `applied`, and continues a `limit` cursor of a read that sent no `as_of` the way a
walking build does, since both order an item's links alike. A cursor of a read that sent
`as_of` is refused across the two builds as made for other filters: this build's digest
counts `as_of` when sent and the older one's never does, so the caller starts the read
again. The older build serves a hub's `next`, which asks for the graph alone and names
no cursor, as a read of the hub's links at depth 1, with `links.depth` in `applied` when
more hops were left. It refuses a cursor past hop 1 as naming a node it does not
continue, and a `cap` cut's `next` that keeps `links` (one naming more than
`knowledge_fetch_max_items` items) with a 422 `limit_exceeded`; a `cap` cut's `next` of
no more items, like the `cut.next` of a page of the text, leaves `links` out, so either
build reads it. A refusal is the safe answer there: a build that does not walk cannot
place a position past hop 1, so serving one would skip or repeat links. Each refusal is
a 422 that names what to send instead, and the read started again, of
`knowledge_fetch_max_items` items at most, is served by either build, at depth 1 with
`applied` on the older one. The older build answers a read of several items without a
`graph` and names `links` in `ignored_args`; the Python SDK's `get_many` raises that
answer as `NotAppliedError` naming `links`, and an HTTP or MCP caller sees `links` in
`ignored_args`.

A build that predates the search filters names `linked_to` and `not_linked` in
`ignored_args` and searches unfiltered; a cursor or a parked page of a filtered search
crosses the builds as [rolling upgrades](rolling-upgrades.md) states.

A build that does not expand a later page of a `search.query` listing by date serves
that page without `linked` and without a `links_expand` leg. The page's `next` that
this build names carries the first call's `expand`, which the older build accepts on a
page and does not use. The `next` that the older build names carries no `expand`: this
build still expands the page under the stored call's `expand`, but a reply budget that
sheds a hit's linked items there names a `knowledge.get` with every relation at the
default authority. The page after it carries `expand` again. Nothing is stored.

The extractors' serving state is computed at each read and never stored, so builds that
compute it differently answer differently while both serve. A build that predates
[extractor audits](#extractor-audits) serves every extractor row at its stored authority,
while a build that has them serves an inline rule's rows as leads until its audit passes
and a shipped rule's as leads once its labels put it below the floor: during the roll the
same links read answers those rows strong or as leads depending on the replica that takes
it. The divergence ends when the last earlier replica stops, and errs only toward strong
links an audit has not yet passed. Nothing is written for it, so a rollback leaves only
the samples and labels in `link_audit_labels`, which the earlier build neither reads nor
needs. `sample` and `label` write those rows, so they wait for the link writers' gate
(`links_open`), as every link write does; `status` reads them at any time. A replica of the
earlier build neither checks a profile's extractor versions nor retires audit rows: a
profile it applies can give a version to another rule, or stop an inline version and
leave its labels, and a source it removes leaves its labels to a source added again under
the name. The census and the erasure steps already cover the table, so a label a later
build writes is erased by this one.

## Source entry points

- `server/knowledge/domain/reference_rules.py`: `ReferenceRule` and its parts,
  `compile`, `compile_pattern`, `compiled_json`, `canonical_json`, `prepare`,
  `code_spans`, `comment_spans`, `quote_spans`, `section_spans`, `match`,
  `MatchContext`, `Budget`, `MatchResult`, `REASONS`, `DROPS`, `default_rules`,
  `default_rule`.
- `server/knowledge/domain/reference_rules_defaults.json`: the shipped rules.
- `server/core/caller_regex.py` (`compile_caller_regex`): RE2, whose refusal carries
  the fragment RE2 names, and where it first stands in the pattern, when RE2 names one.
- `server/core/digit_checks.py`: the Luhn, MOD 97-10 and MOD 11 checks the `checksum`
  validator runs.
- `server/identity/domain/relations.py`: `RelationDef`, `AttributeDef`, `RelationIndex`,
  `check_definition`, `from_row`, `inherited`, `index`, `normalise`, `check_attributes`,
  `settle_authority`.
- `server/identity/domain/relation_seed.py`: the seed vocabulary.
- `server/identity/app/namespace_ontology.py`: `namespace.register_ontology`,
  `namespace.list_ontology`, `load_relations`.
- `server/identity/store/ontology.py`: the statements over `loom.namespace_ontology`.
- `server/knowledge/domain/addresses.py`: `canonical`, `key`, `entity_address`,
  `parse_entity`, `person_address`, `is_person_address`, `strip_mirror`.
- `server/knowledge/domain/item_links.py`: `LinkAssertion`, `ItemRef`, `Writer`,
  `DerivationCounts`, the asserter builders, `owns`, `asserter_kind`, the table names and
  keys; `diff`, `alias_diff`, `cap`, `statements`, a retraction's page sizes
  (`first_page`, `next_page`), `WriteCounts`, `LinkTally`, `Contributor`; the read's
  `EndRow`, `LogicalLink`, `collapse`, `merge_forms`, `render`, `LinkPosition`,
  `RowPosition`, `position_of`, `hub_order`, `WalkLimits`, `WalkPoint`, `plan_hop`,
  `take_steps`, `WalkCursor` and `walk_digest`.
- `server/knowledge/store/item_links.py`: `link_row`, `alias_row`, `derivation_row`,
  `owned_row`, `live_owned`, `live_aliases`, `derivation_records`,
  `pending_items`, `holds_items`, `retract_source_rows`, `mark_source_pending` and the
  inserts; `end_rows`, `alias_rows`, `owned_alias_addresses`.
- `server/knowledge/app/item_links_write.py`: `links_open`, `may_hold_rows`, `plan`,
  `assert_links`, `assert_exact`, `assert_aliases`, `on_wave`, `unsourced`, `retract_source`,
  `retract_late`, `holds_items`, `behind`, `catch_up`, `carry_on_move`, `record_move`,
  `preview_plan`.
- `server/knowledge/domain/source_profile.py`: `SourceProfile`, `LinkFieldRule`,
  `TrustEntry`, `ExtractorSpec`, `extractor_specs`, `merge`, `digest`, `class_digests`,
  `digest_current`, `encode`, `decode`.
- `server/knowledge/domain/extraction.py`: `CompiledExtractor`, `ContainerSpec`,
  `container_of`, `item_facts`, `highest_numbers`, `mention_address`, `contribute`.
- `server/knowledge/domain/facets.py`: `FacetRule` and its rule kinds, `parse_rule`,
  `parse`, `extract`, `FacetResult`, `facet_diff`.
- `server/knowledge/app/facet_rules.py`: `facets_contributor`.
- `server/knowledge/app/facet_reads.py`: `read_facets` and `item_facets`, a fetch's
  facets and their explanation.
- `server/knowledge/store/document_facets.py`: `facet_row`, `owned_row`, `live_facets`,
  `insert_facets`, `item_facets`.
- `server/knowledge/domain/item_keys.py`: `KeySpan`, `KEY_KIND_CHARS_MAX`, `key_value`,
  `spans_of`, `assign`.
- `server/knowledge/app/key_outputs.py`: `Keyed`, `KeyProfile`, `key_profile`, `keyed`,
  `key_spans`, `rows_matcher`, `document_keys`.
- `server/knowledge/domain/declared_links.py`: `declared`, `stated`.
- `server/knowledge/domain/trust_policy.py`: `Origin`, `origin_of`, `decide`.
- `server/knowledge/app/source_profile.py`: `for_sources`, `read`, `for_item`,
  `validate`, `validate_extractors`, `validate_facets`, `compiled_extractors`,
  `compiled_facets`, `extraction_contributor`, `known_numbers`, `apply`, `preview`.
- `server/knowledge/app/source_governance.py`: `_retired_links`, the governance pass's
  retraction of what a source removed in the last day still holds.
- `server/knowledge/app/item_links_read.py`: `scope_for`, `authority_terms`,
  `with_keys`, `resolve`, `visible`, `node_links`, `read_links`, `read_item_links`,
  `answer_graph`, `expand`.
- `server/knowledge/domain/link_audits.py`: `wilson`, `Verdict`, `verdict`,
  `labels_to_promote`, `Serving`, `serving_of`.
- `server/knowledge/store/link_audits.py`: `candidates`, `live_samples`, `sample_row`,
  `recut_row`, `retired_row`, `insert_samples`, `samples`, `sample`, `label_row`,
  `insert_label`, `label_counts`, `org_label_counts`, `audited_versions`,
  `retire_sources`, `retire_versions`, `labelled_orgs`.
- `server/knowledge/app/link_audits.py`: `handle_knowledge_links_audit`, `serving_index`,
  `downgrade_for`, `due_versions`, `fill_serving`, `below_floor_count`.
- `server/knowledge/app/links_expand.py`: `prepare`, `following`, `decorate` and
  `shed_linked`, a search's `expand.links`.
- `server/knowledge/domain/findings.py`: `SchemaLink`, `parse_link`, `loads_link`,
  `link_relation`, `finding_address`, `parse_finding_address`, `finding_title`; and
  `server/knowledge/app/findings.py`: `check_link`, `prepare`, `record_written`,
  `handle_knowledge_links_confirm`, `resolve_records`, an agent's finding.
- `server/knowledge/api/models_links.py`: `LinksRequest`, `ExpandRequest`, the `graph`
  models and `LinkedItem`.
- `server/erasure/store/steps_item_links.py`: the namespace and user erasure steps.
- `schemas/migrations/317_item_links.sql`: the tables and their views.
- `schemas/migrations/324_item_link_writers.sql`: the link writers' marker.

## Invariants

- A rule compiles to RE2 or is refused; no construct is emulated.
- Every candidate the scan reads is accepted, counted as a repeat, or counted under one
  reason.
- A rule that excludes a structure takes no link from text past the bound of that
  structure's scan.
- A rule's code holds no host, template or organisation name; those are data.
- Each spelling of a relation belongs to at most one relation in a namespace's index.
- `normalise` answers a relation's name, never an inverse or an alias.
- A link's addresses are canonical, and its keys are their keys; no entity address
  holds a contact in clear.
- Each pair's owner-keyed table is deleted after its other table, by whole key.
- A held owner keeps its links, aliases and facet values.
- A write replaces only the rows its own asserter classes hold; a source's removal
  tombstones its rules' links and its own board listings' rows, never another source's
  board rows nor a declarer's link.
- A link is stored only after the namespace's registry accepts it.
- A link is read only when the reader reads its owner and both its ends, and nothing
  counts a link the reader cannot read.
- A walk goes on only through items the reader reads, and serves each node and each
  link once across the pages of one read.
- Every link read takes its authority from `authority_terms`, in the statement.
- An unresolved-reference report counts a target resolved only where the admin reads a
  namespace that holds it, and names nothing of the holding item.

## Related

- [Document sources](document-sources.md)
- [Source contract](source-contract.md)
