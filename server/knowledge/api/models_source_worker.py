"""Wire models of `knowledge.source.worker.*`: the ops a worker subject opens and
closes one turn of one assigned document source with, and reads and uploads the source's
copies inside it. No model carries a credential, and no validation error echoes an
input: a claim is a bearer secret for one turn, and a payload is a document's text.

A turn paces its reader's steps, each counted as one upstream call, to a share of its
source's upstream budget: an exchange that sends `budget_want_rps` is answered a
`budget`, which a later exchange, or `knowledge.source.worker.renew` when no other is
due, renews before it ends. A rate-limit answer the turn met rides its next `put`,
`commit` or `renew` as one of `rate_limit_answers`: the allowed header names alone, each
value printable ASCII of at most 64 characters. `stored` takes none: the name holds
`limit`, a field `stored` has, and a build without the field would refuse it as a
misspelling of that field."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from server.core import gcra
from server.core.input_bounds import ClosedModel
from server.knowledge.api.models_access import AccessListIn
from server.knowledge.api.models_contract import DeclaredContract, DeclaredContractField
from server.knowledge.api.models_knowledge import KnowledgeMediaParticipant
from server.knowledge.domain.assigned_source import MAX_ITEM_ID_BYTES
from server.knowledge.domain.entry_links import ENTRY_FACETS_MAX, ENTRY_LINKS_MAX
from server.knowledge.domain.group_cap import GROUP_MEMBERS_MAX
from server.knowledge.domain.source_contract import LINK_PATTERN_MAX, WORDS, Word
from server.knowledge.domain.source_exclusions import MAX_ENTRIES
from server.knowledge.domain.source_fields import MAX_AUTHOR_CHARS, MAX_DATE_CHARS
from server.knowledge.domain.source_worker_observations import (
    MAX_PAYLOAD_CHARS,
    MAX_TAG_CHARS,
    MAX_TAGS,
    MAX_TITLE_CHARS,
    MIME_TYPES,
)
from server.knowledge.domain.source_worker_schedule import (
    CURSOR_HOLD_PASSES,
    DROPPED_KINDS,
    FAILED_REASONS,
    MAX_CHECKPOINT_BYTES,
)
from server.knowledge.domain.transcript_upload import MAX_PARTICIPANTS
from server.knowledge.domain.worker_originals import PayloadKind
from server.memory.api.models_labels import LABELS_MAX, LabelName

_PRIVATE = ConfigDict(hide_input_in_errors=True)
STORED_PAGE_MAX = 500  # not a setting: the stored op's wire contract
FEATURES_MAX = 8  # not a setting: the claim op's wire contract
# A word of a claim's `features`: any short word, so a word a later worker lists is
# ignored rather than refused.
_Feature = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,32}$")]
READER_KEYS_MAX = 16  # not a setting: the commit op's wire contract
READER_OPTIONS_MAX_BYTES = 4096  # not a setting: the commit op's wire contract
_READER_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")
# What a turn reads: a source's documents, or its users and groups.
TurnKind = Literal["documents", "identities"]
IDENTITY_USERS_MAX = 1000  # not a setting: the put_identities op's wire contract
IDENTITY_GROUPS_MAX = 500  # not a setting: the put_identities op's wire contract
# The members one put_identities call carries across its groups, so one page stays one
# bounded insert.
IDENTITY_MEMBERS_MAX = 50_000  # not a setting: the put_identities op's wire contract
# The longest address a user's `email` or a group's member may be.
IDENTITY_EMAIL_MAX = 320  # not a setting: the put_identities op's wire contract
# The longest group id, as long as an address: access lists may name a group by its address.
IDENTITY_GROUP_ID_MAX = 320  # not a setting: the put_identities op's wire contract
# The addresses a directory user lists beyond its primary: the most aliases a person may
# hold (`knowledge_identity_alias_max_per_person`'s upper bound).
IDENTITY_USER_EMAILS_MAX = 50  # not a setting: the put_identities op's wire contract
# The addresses one directory group lists, and the groups it holds.
IDENTITY_GROUP_EMAILS_MAX = 16  # not a setting: the put_identities op's wire contract
IDENTITY_GROUP_EDGES_MAX = 1000  # not a setting: the put_identities op's wire contract
_Member = Annotated[str, StringConstraints(max_length=IDENTITY_EMAIL_MAX)]
_GroupId = Annotated[str, StringConstraints(max_length=IDENTITY_GROUP_ID_MAX)]


def _reader_key(key: str) -> str:
    # Checked here and not as a pattern of the key: a map's JSON Schema keeps
    # `additionalProperties`, which every SDK generator reads as a map.
    if not _READER_KEY.fullmatch(key):
        raise ValueError(
            "a key is a lower-case letter, then up to 39 lower-case letters, digits or _"
        )
    return key


_ReaderKey = Annotated[str, AfterValidator(_reader_key)]
_ReaderLeaf = (
    bool | Annotated[int, Field(ge=0, le=10_000_000)] | Annotated[str, Field(max_length=200)]
)
_ReaderKeys = Field(max_length=READER_KEYS_MAX, fail_fast=True)
_ReaderOptionValue = _ReaderLeaf | Annotated[dict[_ReaderKey, _ReaderLeaf], _ReaderKeys] | None

WANT_RPS_MAX = 1_000  # not a setting: the most requests a second a turn asks for
RATE_LIMIT_ANSWERS_MAX = 16  # not a setting: the rate-limit answers one exchange carries
# The headers of an upstream's answer that say how it limits its callers: the IETF
# RateLimit fields and their older forms, the X-RateLimit convention, Retry-After and the
# Date a Retry-After date is read against. No other header of an answer is taken.
RateHeader = Literal[
    "retry-after",
    "date",
    "ratelimit",
    "ratelimit-policy",
    "ratelimit-limit",
    "ratelimit-remaining",
    "ratelimit-reset",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-ratelimit-window",
]
_RateValue = Annotated[
    str, StringConstraints(max_length=gcra.HEADER_VALUE_MAX, pattern=r"^[\x20-\x7e]*$")
]


class KnowledgeSourceWorkerRateLimitAnswer(ClosedModel):
    """One upstream answer that limited the turn's calls: its status and its rate-limit
    headers. Every process that calls the upstream with the source's credential waits as
    it says."""

    model_config = _PRIVATE

    status: int = Field(..., ge=100, le=599, description="The upstream answer's HTTP status.")
    headers: dict[RateHeader, _RateValue] = Field(
        default_factory=dict,
        max_length=len(get_args(RateHeader)),
        fail_fast=True,
        description="The answer's rate-limit headers by lower-case name, each value printable "
        f"ASCII of at most {gcra.HEADER_VALUE_MAX} characters.",
    )


class KnowledgeSourceWorkerBudget(BaseModel):
    """The share of the source's upstream budget the turn may spend: the worker starts at
    most `rps` steps of its reader a second, each counted as one upstream call, and none
    once the share ends unless an exchange renewed it."""

    # Reader steps a second; 0 while the budget is paused or another caller holds it.
    rps: float
    # Seconds from this answer until the share ends.
    ends_in_s: float
    # Seconds the upstream asked every caller of the credential to wait; 0 for none.
    paused_for_s: float = 0.0
    # Whether a namespace admin declared the source's rate: a reader whose upstream answers
    # no rate limit paces only to a declared rate.
    declared: bool = False


def _want_rps() -> Any:
    return Field(
        None,
        gt=0,
        le=WANT_RPS_MAX,
        description="The reader steps a second the turn could use, sent when its budget "
        "share is due for renewal; the answer's `budget` is the share it may spend. Left out, "
        "the answer carries no budget.",
    )


def _share() -> Any:
    """An answer's `budget`: left out of the answer when the exchange asked for none, so a
    worker that sends no budget field reads the same answer as before."""
    return Field(None, exclude_if=lambda share: share is None)


def _rate_limit_answers() -> Any:
    return Field(
        default_factory=list,
        max_length=RATE_LIMIT_ANSWERS_MAX,
        description=f"The upstream's rate-limit answers the turn met since its last exchange, "
        f"at most {RATE_LIMIT_ANSWERS_MAX}; every process that calls the upstream with the "
        "source's credential waits as they say.",
    )


class KnowledgeSourceWorkerClaimInput(BaseModel):
    """Ask for one turn of one document source assigned to the calling worker subject.
    Only a service account calling as itself is answered with a turn; any other caller,
    and a subject no source is assigned to, is answered `none`. An agent's subject is
    offered the sources of its own namespace; any other subject is offered the sources
    that name it across the org, 2,000 at most, in the namespaces where its token holds
    the writer role. The answer names the source due longest whose reader and profile
    digest the call lists, with a `claim` that proves the turn to
    `knowledge.source.worker.commit` until the turn ends: by its last commit, by its age,
    or by any rewrite of the source's registration. With `name` and `namespace` the call
    is offered that one source and no other, as an owner's service claims the push source
    it sends (a server that lists `push_contract` among its `server_features`)."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    readers: list[str] = Field(
        ...,
        min_length=1,
        max_length=16,
        description="The readers this worker runs, 1-16 names; a source of another reader "
        "is not offered.",
    )
    profile_digests: list[str] = Field(
        ...,
        min_length=1,
        max_length=64,
        description="The SHA-256 digests of the reader profiles this worker holds, 1-64; a "
        "source approved on another profile is not offered.",
    )
    budget_want_rps: float | None = _want_rps()
    features: list[_Feature] = Field(
        default_factory=list,
        max_length=FEATURES_MAX,
        description=f"What this worker runs of the turn protocol, at most {FEATURES_MAX} "
        "short lower-case words: `qualify_canary` puts the access probe a qualification "
        "turn names; `qualify_revision` qualifies a revision of a source's spec it holds "
        "beside the assigned one. A word this server does not know is ignored.",
    )
    kinds: list[TurnKind] = Field(
        default=["documents"],
        min_length=1,
        max_length=2,
        description="The turn kinds this worker runs: `documents`, and `identities` when one "
        "of its readers reads a source's users and groups. An identity turn is offered only "
        "to a claim that lists it and sends budget_want_rps, and before any document turn.",
    )
    name: str = Field(
        "",
        max_length=64,
        description="The one source to offer, by its name; '' for every source assigned to "
        "the caller. Sent with `namespace`.",
    )
    namespace: str = Field(
        "",
        max_length=256,
        description="The namespace of the source `name` names; required with `name`.",
    )

    @model_validator(mode="after")
    def _named_in_namespace(self) -> KnowledgeSourceWorkerClaimInput:
        if self.name and not self.namespace:
            raise ValueError("namespace: required with name")
        return self


class KnowledgeSourceWorkerItem(BaseModel):
    # The account host's opaque id of one document, or of the one container of a `listed`
    # source.
    id: str


class KnowledgeSourceWorkerCanary(BaseModel):
    """The access probe a qualification turn puts before its listing: one document whose
    access list names a member and a group that no reader can be, which the server reads
    as a non-member, as the unmapped group and as the member once the turn's last commit
    lands, then retires."""

    # The host's id of the probe document: `loom-canary-<16 hex>`.
    document_id: str
    # The one email the probe's list names: `canary-<16 hex>@probe.invalid`.
    member: str
    # The one group the probe's list names, which no reader's groups hold.
    group: str


class KnowledgeSourceWorkerQualify(BaseModel):
    """The server asks the turn to qualify its source's spec: run the conformance harness
    on the spec's recorded fixtures and against the upstream before the listing, and send
    the report with the turn's last commit."""

    # Where the harness runs: `live`, the recorded fixtures and then the upstream.
    stage: Literal["live"] = "live"
    # `first`: no report is stored for the spec's digest; `retry`: the stored one failed a
    # word on what a later run may not meet, such as the upstream's answer to a live check;
    # `request`: a namespace admin asked for one (`knowledge.source.sync_now` with
    # `qualify`); `nightly`: the stored report ran live and a day passed since a run.
    reason: Literal["first", "retry", "request", "nightly"]
    # For a mirrored source, from a claim that lists `qualify_canary`: the access probe to
    # put after the harness, and before the listing, which leaves it out of its absence
    # check. None asks for none.
    canary: KnowledgeSourceWorkerCanary | None = Field(
        None, exclude_if=lambda canary: canary is None
    )
    # For a claim that lists `qualify_revision`: the turn's `profile_digest` is a revision
    # of the spec a namespace admin asked to qualify, held beside the assigned one. The
    # turn runs the harness and the access probe alone, lists nothing and puts no other
    # document, and its last commit sends the revision's contract as `revision_contract`.
    revision: bool = Field(False, exclude_if=lambda revision: not revision)


class KnowledgeSourceWorkerMailbox(BaseModel):
    """One mailbox a mail source names, as a claim answers it."""

    address: str
    # '' when the turn reads the mailbox's threads; else why it is withheld: `mailbox_pending`
    # or `mailbox_unmapped` until the worker's evidence admits it, or `mailbox_refused:<rule>`
    # for one the guard refused. The worker reports the evidence of every mailbox either way.
    withheld: str = ""


class KnowledgeSourceWorkerTurn(BaseModel):
    """The source a claimed turn syncs, as its assignment registered it."""

    # The namespace the source's copies live in, and its name there.
    namespace: str
    name: str
    # The registration's id.
    source_id: str
    # The reader to run, the host's id of the connection and that connection's generation.
    reader: str
    ref: str
    generation: int
    # The approved reader profile's SHA-256; on a turn whose `qualify.revision` is set,
    # the revision's.
    profile_digest: str
    # `selected`: the items are the documents; `listed`: the one item is a container.
    selection: str
    # Whether a turn that is not `full` asks the container only for what changed.
    changed_since: bool
    items: list[KnowledgeSourceWorkerItem] = Field(default_factory=list)
    # Whether this turn lists everything: asked for, or, on a source the worker lists
    # (every reader but `push`), owed by age or the registration changed.
    full: bool
    # The cursor the worker's last commit stored for this registration; '' = none.
    checkpoint: str = ""
    # Documents the source may still keep.
    remaining_documents: int = 0
    # The host's ids of the documents on the source's exclusion list, as this claim
    # read it: the turn skips them, and an upload of one stores nothing.
    excluded: list[str] = Field(default_factory=list, max_length=MAX_ENTRIES)
    # How a failing listing page of a mapping that sends its page size is asked again:
    # the smallest size it is asked at, and how many times before the listing ends there.
    page_size_floor: int = Field(default=1, ge=1, le=100)
    page_retries: int = Field(default=6, ge=0, le=10)
    # `namespace`: every reader of the namespace reads the copies; `mirrored`: each copy is
    # read by the readers its upload's access list admits, and an upload without one is
    # not stored.
    access: Literal["namespace", "mirrored"] = "namespace"
    # With `mirrored`: seconds a stored list is trusted after its `checked_at`; every
    # turn lists everything (a push source's only on a full request), and a document
    # whose stored list is older than half of this is uploaded again. 0 for `namespace`.
    permission_lag_bound_s: int = 0
    # From a server that lists `contract_v2`: qualify the spec before this turn's listing.
    # None asks for no qualification.
    qualify: KnowledgeSourceWorkerQualify | None = Field(
        None, exclude_if=lambda qualify: qualify is None
    )
    # The capability words the conformance harness proved for the turn's `profile_digest`.
    # A reader that says `removal_needs_proof` retires a copy on its `gone` answers only
    # under `removal_evidence`, and on what a complete listing leaves unnamed only under
    # `complete_enumeration`.
    proven: list[Word] = Field(default_factory=list)
    # The turns that may still keep the cursor on a page where a document failed with
    # `upstream_unavailable` or `timeout`, counted until a commit moves it, so the next turn
    # lists that page again; at 0 the turn moves on and the document stays counted failed.
    cursor_hold_left: int = Field(default=0, ge=0, le=CURSOR_HOLD_PASSES)
    # The earliest item time a new copy is stored at, ISO 8601 in UTC: the later of the
    # source's retention cut-off and its first-run window's floor. The turn fetches no
    # listed document older than it that holds no copy; a put of one stores nothing. ''
    # for none.
    item_floor: str = ""
    # Of a mail source, from a server that lists `mail_sources`: each mailbox it names and
    # whether this turn withholds it. None for any other source.
    mailboxes: list[KnowledgeSourceWorkerMailbox] | None = Field(
        default=None, exclude_if=lambda mailboxes: mailboxes is None
    )


class KnowledgeSourceWorkerAttention(BaseModel):
    """A source assigned to the caller that no turn starts on until a person acts."""

    namespace: str
    name: str
    # `needs_reconnect`, `blocked`, `revoked` or `upstream_disabled`; on a `none` answer
    # also `qualification_required`: a mirrored source whose per-document permissions are
    # not proven, by a worker that does not put the access probe or after a probe that
    # failed. Its turns go on, each copy read through its own access list.
    status: str
    # The error code a `blocked` source ended on; '' for another status.
    reason: str = ""


class KnowledgeSourceWorkerClaimOutput(BaseModel):
    # `claimed`: a turn is the caller's; `none`: nothing to do now.
    status: str
    # With `none`: seconds until the caller's next source is due, 15 at least and the
    # deployment's sync interval at most.
    retry_after_s: int = 0
    # With `claimed`: the turn's proof, sent with every commit. A secret of the turn.
    claim: str = ""
    # With `claimed`: seconds until the turn ends by its age.
    turn_ends_in_s: int = 0
    # With `claimed`: the source to sync.
    source: KnowledgeSourceWorkerTurn | None = None
    # With `none`: up to 8 of the caller's sources that wait for a person.
    attention: list[KnowledgeSourceWorkerAttention] = Field(default_factory=list)
    # What this server serves of the worker protocol, one word each: a worker sends a field
    # only when its word is listed. `budget_reservations`: the turn ops answer and renew a
    # `budget`, and `knowledge.source.worker.renew` is served. `access_lists`: a put takes
    # `access` and stores it, and a mirrored source's turn is offered. `discoverability`:
    # a put's `access` takes `discoverability` and stores it. `contract_v2`: a turn may
    # name `qualify`, and the last commit's `qualification` is stored. `put_dates`: a put
    # takes `created_at` and `source_author` and stores them. `contract_declared`: a done
    # commit's `contract` is stored. `link_patterns`: a done commit's `link_pattern` and
    # `link_pattern_check` are stored. `upstream_disabled`: a commit takes that error code
    # and `disabled_action`. `put_batch`: `knowledge.source.worker.put_batch` is served.
    # `push_contract`: a claim's `name` and `namespace` pick the one source offered, and a
    # push source's turn is full only when its owner asked for a full one.
    # `api_version_hold`: a commit takes the error `api_version_changed` and its
    # `observed_api_version`. `originals`: a put takes `payload_kind` `original` and
    # `transcript`, and POST /v1/knowledge.upload takes an upload under the turn's claim.
    # `mail_sources`: a mail source's turn names its `mailboxes`, and the last commit's
    # `mailbox_evidence` is stored.
    server_features: list[str] = Field(default_factory=list, max_length=32)
    # With `claimed` and `budget_want_rps`: the turn's share of its source's upstream budget.
    budget: KnowledgeSourceWorkerBudget | None = _share()
    # With `claimed`: `documents`, a turn that lists and uploads the source's documents
    # and ends with a commit; `identities`, one that reads its users and groups and sends
    # them with knowledge.source.worker.put_identities, with no item, listing or commit.
    turn_kind: TurnKind = "documents"


class KnowledgeSourceWorkerCounts(BaseModel):
    """What a turn did so far, in documents."""

    model_config = _PRIVATE

    listed: int = Field(default=0, ge=0, description="Documents the listing returned.")
    uploaded: int = Field(default=0, ge=0, description="Documents written: new or changed.")
    unchanged: int = Field(default=0, ge=0, description="Documents already stored as listed.")
    too_large: int = Field(default=0, ge=0, description="Documents over the size a copy may have.")
    failed: int = Field(default=0, ge=0, description="Documents the worker could not read or send.")
    over_cap: int = Field(
        default=0, ge=0, description="Documents not imported: the source is at its limit."
    )
    over_cap_moved: int = Field(
        default=0,
        ge=0,
        description="Documents among `over_cap` that moved and hold a copy the limit left as "
        "it was made: at the id listed, when the limit kept out the id they moved to, or at "
        "the id they moved to, when the id listed holds none.",
    )
    over_budget: int = Field(
        default=0,
        ge=0,
        description="Documents not imported: the model gateway refused the embedding call "
        "for the namespace's identity.",
    )
    absent: int = Field(
        default=0,
        ge=0,
        description="Copies the turn's complete listing no longer names, all of them: the "
        "total its `absent` observations add up to over the turn's commits; 0 until the "
        "listing completed.",
    )
    access_missing: int = Field(
        default=0,
        ge=0,
        description="Documents of a mirrored source not stored for want of a usable access "
        "list: the worker read none, or the server refused the one uploaded.",
    )
    acl_stale: int = Field(
        default=0,
        ge=0,
        description="Documents the worker sent nothing of because their access list was "
        "read upstream longer ago than the source's permission lag.",
    )
    withheld_n1: int = Field(
        default=0,
        ge=0,
        description="Documents the worker kept back from a server that cannot store them: "
        "one that carries an access list where the server stores none, or a file where the "
        "server takes none.",
    )
    fields_dropped: int = Field(
        default=0,
        ge=0,
        description="Fields the reader's field profile left out of the records it read.",
    )
    redactions_domain: int = Field(
        default=0,
        ge=0,
        description="Values the field profile replaced with an email address's domain.",
    )
    redactions_mask: int = Field(
        default=0, ge=0, description="Values the field profile replaced with `masked`."
    )
    redactions_drop: int = Field(
        default=0, ge=0, description="Values the field profile deleted from a kept field."
    )
    profile_refused: int = Field(
        default=0,
        ge=0,
        description="Documents not sent: their record does not have the shape the reader's "
        "field profile needs.",
    )
    queued: int = Field(
        default=0, ge=0, description="Originals handed to transcription, waiting for it."
    )
    no_extractor: int = Field(
        default=0,
        ge=0,
        description="Originals of a format no extractor or transcriber of the deployment reads.",
    )
    object_missing: int = Field(
        default=0, ge=0, description="Objects the worker found missing from their bucket."
    )
    object_mismatch: int = Field(
        default=0,
        ge=0,
        description="Objects whose size or SHA-256 differs from what their row names.",
    )
    object_refused: int = Field(
        default=0,
        ge=0,
        description="Objects their bucket refused to serve the worker: a 4xx answer other "
        "than 404, 408 and 429, such as AccessDenied.",
    )
    object_outside: int = Field(
        default=0,
        ge=0,
        description="Object rows naming a bucket or prefix outside the worker's profile, "
        "refused before any request.",
    )
    extraction_failed: int = Field(
        default=0,
        ge=0,
        description="Originals the extractor or the transcriber refused; a document is fetched "
        "again at each listing, audio or video refused for good once its SHA-256 changes.",
    )
    objects_audio: int = Field(
        default=0, ge=0, description="Object rows the turn handled whose media type is audio."
    )
    objects_video: int = Field(
        default=0, ge=0, description="Object rows the turn handled whose media type is video."
    )
    objects_document: int = Field(
        default=0, ge=0, description="Object rows the turn handled of any other media type."
    )
    links_invalid: int = Field(
        default=0,
        ge=0,
        description="Declared links of the turn's uploads not kept with their copy, which "
        "the worker could not read or the put found malformed, and links of its copies "
        "their derive held back, for a target that holds a contact, a person's while the "
        "profile's person_edges is off or a value that names no link, or whose attribute "
        "or address the write found not of its type.",
    )
    facets_invalid: int = Field(
        default=0,
        ge=0,
        description="Declared facet values of the turn's uploads not kept with their copy: "
        "the worker could not read them, or the put found them malformed.",
    )
    links_refused: Annotated[dict[_ReaderKey, Annotated[int, Field(ge=0)]], _ReaderKeys] = Field(
        default_factory=dict,
        description="Links of the turn's copies the relation registry refused, by reason, "
        "as the puts answered them.",
    )
    links_capped: int = Field(
        default=0,
        ge=0,
        description="Links of the turn's copies not stored because their copy already "
        "states LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX links, as the puts answered them.",
    )
    facets_dropped: int = Field(
        default=0,
        ge=0,
        description="Facet values of the turn's copies their derive did not store, as the "
        "puts answered them: a value its rule's type could not read or past a bound, or "
        "one declared under a field no facet rule's id names.",
    )
    pages: int | None = Field(
        default=None,
        ge=0,
        description="Listing pages the turn's commits finished; null from a worker that "
        "counts none.",
    )
    passed: int | None = Field(
        default=None,
        ge=0,
        description="Documents the finished pages named; null from a worker that counts "
        "none, whose `listed` stands for it.",
    )


class KnowledgeSourceWorkerObservation(BaseModel):
    """One document the upstream no longer serves to the source's connection."""

    model_config = _PRIVATE

    document_id: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ITEM_ID_BYTES,
        description="The host's id of the document, as it was uploaded.",
    )
    kind: Literal["gone", "absent", "denied"] = Field(
        ...,
        description="`gone`: the upstream said the id no longer exists; `denied`: it "
        "refused the document to the connection; `absent`: a listing did not return it.",
    )


FAILED_REASONS_MAX = 16  # not a setting: the commit op's bound on its failure reasons
# A failed document's reason as a commit names it: checked against FAILED_REASONS by the
# commit's handler, so a map's JSON Schema keeps its plain keys.
_FailedReasons = dict[Annotated[str, StringConstraints(max_length=32)], Annotated[int, Field(ge=0)]]

REPORT_REASON_MAX = 64  # not a setting: the commit op's bound on a report's reason
REPORT_FIXTURE_MAX = 128  # not a setting: the commit op's bound on a fixture's name
REPORT_VERSION_MAX = 64  # not a setting: the commit op's bound on an upstream API version
REPORT_CHECKS_MAX = 4  # not a setting: the checks a report carries beside its words
_REASON = r"^[a-z0-9_:.-]*$"


class KnowledgeSourceWorkerWordResult(ClosedModel):
    """One capability word as the conformance harness judged it."""

    model_config = _PRIVATE

    word: Word = Field(..., description="The capability word.")
    outcome: Literal["proven", "failed", "not_claimed"] = Field(
        ...,
        description="`proven`: its criterion held; `failed`: it did not; `not_claimed`: the "
        "spec does not claim the word.",
    )
    reason: str = Field(
        "",
        max_length=REPORT_REASON_MAX,
        pattern=_REASON,
        description="With `failed`: the rule the word broke, a code; '' otherwise.",
    )
    fixture: str = Field(
        "",
        max_length=REPORT_FIXTURE_MAX,
        pattern=r"^[A-Za-z0-9_./-]*$",
        description="The name of the fixtures directory the word was judged on; '' for none.",
    )


class KnowledgeSourceWorkerCheck(ClosedModel):
    """A check the report carries beside its words, which proves no word."""

    model_config = _PRIVATE

    name: Literal["mcp_conformance"] = Field(..., description="The check.")
    outcome: Literal["passed", "failed", "not_run"] = Field(..., description="Its outcome.")
    reason: str = Field(
        "",
        max_length=REPORT_REASON_MAX,
        pattern=_REASON,
        description="With `failed`: the rule it broke, a code; '' otherwise.",
    )


class KnowledgeSourceWorkerLinkPatternCheck(ClosedModel):
    """The harness's check of the link pattern a spec declares on its recorded fixtures:
    each fixture document's link resolves through the pattern to that document's own id."""

    model_config = _PRIVATE

    outcome: Literal["passed", "failed"] = Field(..., description="Its outcome.")
    reason: str = Field(
        "",
        max_length=REPORT_REASON_MAX,
        pattern=_REASON,
        description="With `failed`: the rule it broke, a code such as `link_pattern:no_match`; "
        "'' otherwise.",
    )
    fixture: str = Field(
        "",
        max_length=REPORT_FIXTURE_MAX,
        pattern=r"^[A-Za-z0-9_./-]*$",
        description="With `failed`: the name of the fixture file the check failed on; '' "
        "otherwise.",
    )


class KnowledgeSourceWorkerQualification(ClosedModel):
    """The conformance report of the spec a turn ran: every capability word once."""

    model_config = _PRIVATE

    spec_digest: str = Field(
        ..., pattern=r"^[0-9a-f]{64}$", description="The SHA-256 of the spec the report judged."
    )
    stage: Literal["offline", "live"] = Field(
        ...,
        description="`offline`: on the recorded fixtures alone; `live`: on them and then "
        "against the upstream.",
    )
    api_version: str = Field(
        "",
        max_length=REPORT_VERSION_MAX,
        pattern=r"^[A-Za-z0-9._:-]*$",
        description="The upstream API version the report ran against; '' when unknown.",
    )
    results: list[KnowledgeSourceWorkerWordResult] = Field(
        ...,
        min_length=1,
        max_length=len(WORDS),
        description=f"Each capability word once, {len(WORDS)} at most.",
    )
    checks: list[KnowledgeSourceWorkerCheck] = Field(
        default_factory=list,
        max_length=REPORT_CHECKS_MAX,
        description=f"Checks beside the words, at most {REPORT_CHECKS_MAX}.",
    )
    ran_at: AwareDatetime = Field(..., description="When the harness ran, with an offset.")

    @model_validator(mode="after")
    def _each_word_once(self) -> KnowledgeSourceWorkerQualification:
        if len({r.word for r in self.results}) != len(self.results):
            raise ValueError("results name each word once")
        return self


class KnowledgeSourceWorkerTableKit(BaseModel):
    """What a table reader's contract checks found at the turn's start."""

    model_config = _PRIVATE

    passed: bool = Field(..., description="Every check passed.")
    check: str = Field(
        "", max_length=32, description="The check that failed, such as `grants`; '' for none."
    )
    detail: str = Field(
        "",
        max_length=200,
        description="What the failed check found, naming a column, a type or a grant and "
        "never a value; '' for none.",
    )


class KnowledgeSourceWorkerTableContract(BaseModel):
    """The table contract a table or push source's reader declares, and what its contract
    checks found."""

    model_config = _PRIVATE

    contract: Literal[1] = Field(..., description="The contract's version.")
    kind: Literal["table", "push"] = Field("table", description="The reader's kind.")
    access: Literal["namespace", "per_document"] = Field(
        ...,
        description="Who reads the copies: every reader of the namespace, or each copy's "
        "own access list.",
    )
    deletion_mode: Literal["column", "snapshot", "listing"] = Field(
        ...,
        description="How a document goes: a row marked deleted, or private under a profile "
        "without allow_private; a row no longer in the table; or a document a complete "
        "listing no longer names.",
    )
    permission_lag_s: int | None = Field(
        None,
        ge=60,
        le=604_800,
        description="With per_document access: the seconds after a row's access list was "
        "read upstream that it is sent with it.",
    )
    kit: KnowledgeSourceWorkerTableKit | None = Field(
        None, description="What the turn's contract checks found; none before they ran."
    )


class KnowledgeSourceWorkerMailboxEvidence(ClosedModel):
    """What the worker read of one mailbox its mapping names."""

    address: str = Field(..., max_length=254, description="The mailbox's address.")
    type: Literal["shared", "group", "list", "resource", "user", ""] = Field(
        "", description="The mailbox's type as the directory reports it; '' for none."
    )
    converted_from: Literal["user", ""] = Field(
        "", description="`user` when the directory reports it converted from a user mailbox."
    )
    credential_scope: Literal["mailboxes", "wider", "unscoped", ""] = Field(
        "",
        description="What the credential reaches: `mailboxes`, the named set; `wider`, more; "
        "`unscoped`, the provider cannot scope it; '' when the mapping reports none.",
    )
    failed: bool = Field(
        False, description="The read failed: the mailbox keeps the evidence stored before."
    )


class KnowledgeSourceWorkerCommitInput(BaseModel):
    """Record a claimed turn's progress, and with `done` its outcome, which ends the
    turn. The claim must still be current: 409 CLAIM_LOST once the turn ran past its
    bound, the source's registration was rewritten, or for any caller but the source's
    worker subject, and nothing is written. A commit whose `seq` is not above the turn's
    last one changes nothing and answers `ok`, so a retry is safe. `observations` name
    documents the upstream no longer serves: the source's copy of each is retired before
    the checkpoint is stored, or, on a last commit with `error: access_revoked`, with
    the source's other copies once the commit is recorded. An `absent` one is accepted
    only in a `full` turn of a `listed` source, with `listing: complete`, no `error` and
    `counts.listed` above 0; anywhere else the whole commit is refused. When the turn's
    absent total (`counts.absent`, or the `absent` observations sent so far when that is
    larger) is over the deployment's `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` of a source
    of 20 copies or more, the commit's `absent` observations retire nothing, the commit
    is recorded and the answer's `absent_held` is that total, until
    `knowledge.source.sync_now` with `accept_absent` accepts the loss for one turn.
    Legal holds that cannot be read, or a hold placed since its read, keep a reported
    copy and refuse the commit with 503 HOLDS_UNREADABLE, and no checkpoint is stored,
    except on a last commit with `error: access_revoked`, which retires every copy of
    the source and is recorded while the holds are unread."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    seq: int = Field(..., ge=1, description="This commit's number in the turn, from 1, rising.")
    checkpoint: str = Field(
        "",
        max_length=MAX_CHECKPOINT_BYTES,
        description=f"The worker's cursor, at most {MAX_CHECKPOINT_BYTES} bytes; the next "
        "claim of this registration returns it.",
    )
    # What the turn did so far, in documents.
    counts: KnowledgeSourceWorkerCounts = Field(default_factory=KnowledgeSourceWorkerCounts)
    done: bool = Field(False, description="End the turn with this commit.")
    listing: Literal["complete", "partial"] = Field(
        "partial",
        description="With `done`: `complete` when the listing reached its end, `partial` "
        "when more is left for the next turn.",
    )
    error: str = Field(
        "",
        max_length=32,
        description="With `done`: why the turn failed, one of reconnect_required, "
        "tool_not_allowed, server_off, mapping_changed, api_version_changed, rate_limited, "
        "upstream_unavailable, timeout, protocol, internal, access_revoked, "
        "upstream_disabled; '' when it did not.",
    )
    disabled_action: str = Field(
        "",
        max_length=200,
        description="With `error: upstream_disabled` (the upstream's admin turned its API "
        "off, so no turn is offered until a person asks for a sync): what an admin of the "
        "upstream does to turn it back on, as the reader's mapping names it; '' gives the "
        "default.",
    )
    observed_api_version: str = Field(
        "",
        max_length=REPORT_VERSION_MAX,
        pattern=r"^[\x21-\x7e]*$",
        description="With the error `api_version_changed`: the API version the upstream "
        "reported, at most 64 visible ASCII characters, `unprintable` for one with any "
        "other character, '' for none. The source shows it while it stays on the profile "
        "the turn read through and no later turn ends otherwise.",
    )
    observations: list[KnowledgeSourceWorkerObservation] = Field(
        default_factory=list,
        description="Documents the upstream no longer serves, at most the deployment's "
        "`LOOM_KNOWLEDGE_SOURCE_RETIRE_DOCUMENTS_PER_PASS` (40) a commit and never more "
        "than 500; one the source holds no copy of is ignored.",
        fail_fast=True,
    )
    absence_cut: bool = Field(
        False,
        description="With `done`, where an `absent` observation is accepted, from a turn "
        "that reported none: the turn's time cut its absence check, so a held retirement "
        "stays held; any other commit is refused.",
    )
    absence_checked: bool = Field(
        False,
        description="With `done`, where an `absent` observation is accepted: the turn's "
        "absence check ran to its end over a listing its reader read whole, so every copy "
        "the listing did not name was reported `absent`. Without it, as after a listing "
        "resumed from a checkpoint, the listing clears neither a held retirement nor "
        "`profile_changed`. Read on no other commit, nor with `absence_cut`.",
    )
    absence_retires: bool = Field(
        True,
        description="With `done`: false from a reader that retires no copy by absence, as a "
        "table whose upstream marks each row it removes, so a turn that reported no copy "
        "`absent` clears a retirement the share guard held. Read on no other commit.",
    )
    fields_digest: str | None = Field(
        None,
        pattern=r"^([0-9a-f]{64})?$",
        description="The digest of the field profile the turn's reader reads through, '' "
        "for a reader without one; a digest other than the one the source's last commit "
        "named marks it `profile_changed`. None, from a turn that bound no reader, changes "
        "nothing.",
    )
    reader_options: Annotated[dict[_ReaderKey, _ReaderOptionValue], _ReaderKeys] | None = Field(
        default=None,
        description="With `done`: the reader profile's options as the worker reads them, "
        "shown on the source; at most 16 keys of `[a-z][a-z0-9_]`, up to 40 characters, one "
        "level of nesting and 4,096 bytes as JSON; None keeps what the last turn sent.",
    )
    reader_stats: Annotated[dict[_ReaderKey, Annotated[int, Field(ge=0)]], _ReaderKeys] | None = (
        Field(
            default=None,
            description="With `done`: the reader's own counts for the turn, such as Markdown "
            "fallbacks and redirects followed or refused; None keeps the last turn's.",
        )
    )
    qualification: KnowledgeSourceWorkerQualification | None = Field(
        None,
        description="With `done`, on a turn whose claim named `qualify`: the conformance "
        "report of the spec the turn ran, stored when its `spec_digest` is the assigned "
        "profile's digest.",
    )
    contract: DeclaredContractField = None
    canary_put: bool = Field(
        False,
        description="With `done`, on a turn whose claim named `qualify.canary`: the access "
        "probe was put and stored. Default false.",
    )
    link_pattern: str | None = Field(
        None,
        max_length=LINK_PATTERN_MAX,
        description="With `done`, from a worker whose claim answer lists `link_patterns`: "
        "the link pattern the bound spec declares, '' for none. A pattern that breaks a rule "
        "of the template is stored as none.",
    )
    link_pattern_check: KnowledgeSourceWorkerLinkPatternCheck | None = Field(
        None,
        description="With `done` and `qualification`, from a worker whose claim answer "
        "lists `link_patterns`, for a spec that declares a link pattern: the harness's check "
        "of it on the recorded fixtures, stored with the report.",
    )
    revision_contract: DeclaredContract | None = Field(
        None,
        description="With `done`, on a turn whose claim named `qualify.revision`: the "
        "contract the revision declares, sent in place of `contract`, which such a turn "
        "does not store.",
    )
    table_contract: KnowledgeSourceWorkerTableContract | None = Field(
        None,
        description="With `done`, from a table or push reader: the contract it reads under "
        "and what its contract checks found, shown on the source while it is assigned on "
        "this profile; None keeps what the last turn sent.",
    )
    held: bool = Field(
        False,
        description="With `done`: the turn kept its cursor on a page where a document failed "
        "with `upstream_unavailable` or `timeout`, spending one of the claim's "
        "`cursor_hold_left`, so the next turn lists that page again.",
    )
    failed_reasons: _FailedReasons = Field(
        default_factory=dict,
        max_length=FAILED_REASONS_MAX,
        fail_fast=True,
        description="Why the turn's `failed` documents failed so far, documents by reason, "
        f"each one of {', '.join(FAILED_REASONS)}; another reason refuses the commit.",
    )
    dropped_elements: dict[
        Annotated[str, StringConstraints(max_length=32)], Annotated[int, Field(ge=0)]
    ] = Field(
        default_factory=dict,
        max_length=len(DROPPED_KINDS),
        fail_fast=True,
        description="The elements the HTML conversion of the documents the turn fetched left "
        "out so far, by kind, such as `script`, `img` or `table_in_cell`; a kind the server "
        "does not count refuses the commit. Stored with each commit and shown on the source "
        "as `sync.dropped_elements`; empty when the turn left none out.",
    )
    mailbox_evidence: list[KnowledgeSourceWorkerMailboxEvidence] | None = Field(
        None,
        max_length=500,
        description="With `done`, of a mail source, to a server that lists `mail_sources`: "
        "the evidence of every mailbox the worker's mapping names, those the claim withheld "
        "included; a mailbox of the source the list leaves out is one the mapping does not "
        "name. None reports nothing.",
    )
    total_estimate: int | None = Field(
        None,
        ge=0,
        le=10**12,
        description="The upstream's estimate of the documents the turn's listing names, "
        "when it gives one; null keeps the turn's last.",
    )
    budget_want_rps: float | None = _want_rps()
    rate_limit_answers: list[KnowledgeSourceWorkerRateLimitAnswer] = _rate_limit_answers()


class KnowledgeSourceWorkerCommitOutput(BaseModel):
    # `ok`: recorded, or already recorded by an earlier commit of the turn.
    status: str
    # After `done`: seconds until the source's next turn is due; 0 otherwise.
    next_due_s: int = 0
    # The registration's id.
    source_id: str = ""
    # Copies this commit retired: the accepted observations the source held a copy of,
    # and with `access_revoked` the copies retired before the answer.
    retired: int = 0
    # The turn's absent total while its `absent` observations are held, over the share
    # of the source's copies one turn may retire: none of them was retired, and the
    # turn sends no further one. 0 when none is held.
    absent_held: int = 0
    # For a commit that carried `qualification`: `stored`; `stored_revision` on a turn that
    # qualified a revision of the spec, stored beside the assigned spec's report;
    # `other_digest` when the report judged another spec than the turn's, which is not
    # stored; `not_last_commit` for a commit without `done`. '' for a commit without one.
    qualification: Literal["", "stored", "stored_revision", "other_digest", "not_last_commit"] = ""
    # With `budget_want_rps`, unless the commit ended the turn: the turn's renewed share;
    # a resend under the same idempotency key answers it again when the budget may no
    # longer hold it, so a worker takes no share from a resend's answer.
    budget: KnowledgeSourceWorkerBudget | None = _share()


class KnowledgeSourceWorkerStoredInput(BaseModel):
    """Read one page of what a claimed source holds: for each copy the host's document
    id, the revision it was uploaded at, its stored hash and whether it is searchable.
    With `document_ids` the pages hold the source's copies of those documents and no
    other: a document the source holds no copy of is left out. No document text is
    answered. The claim must be current: 409 CLAIM_LOST otherwise, and for any caller
    but the source's worker subject."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    after: str = Field(
        "", max_length=64, description="The `next` of the page before; '' for the first page."
    )
    limit: int = Field(
        STORED_PAGE_MAX,
        ge=1,
        le=STORED_PAGE_MAX,
        description=f"Copies a page holds at most, 1-{STORED_PAGE_MAX}; a page also stops "
        "at 1,000,000 bytes.",
    )
    document_ids: list[
        Annotated[str, StringConstraints(min_length=1, max_length=MAX_ITEM_ID_BYTES)]
    ] = Field(
        default_factory=list,
        max_length=STORED_PAGE_MAX,
        description=f"The host's ids of the documents to answer the copies of, at most "
        f"{STORED_PAGE_MAX}; empty for every copy of the source.",
    )
    budget_want_rps: float | None = _want_rps()


class KnowledgeSourceWorkerStoredItem(BaseModel):
    # The host's id of the document, as it was uploaded.
    document_id: str
    # The revision the copy was uploaded at.
    revision: str
    # The stored document's hash, computed by the server; opaque to the worker.
    content_sha256: str
    # Whether the copy's chunks are live: one that is not is uploaded again.
    searchable: bool
    # When the copy's access list was read upstream, ISO 8601; '' for a copy stored
    # without one.
    access_checked_at: str = ""


class KnowledgeSourceWorkerStoredOutput(BaseModel):
    items: list[KnowledgeSourceWorkerStoredItem] = Field(default_factory=list)
    # The `after` of the next page; '' when this page ends the source.
    next: str = ""
    # With `budget_want_rps`: the turn's renewed share; a resend under the same
    # idempotency key answers it again when the budget may no longer hold it, so a worker
    # takes no share from a resend's answer.
    budget: KnowledgeSourceWorkerBudget | None = _share()


class _TurnCall(BaseModel):
    """The fields that name a claimed turn: its source and its claim."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")


class KnowledgeSourceWorkerDocument(BaseModel):
    """The fields of one uploaded document: a put's, and each entry's of a put_batch,
    which widens `mime_type` and `payload_encoding` to a document type's bytes. Each of
    the two names the encodings it takes."""

    model_config = _PRIVATE

    document_id: str = Field(
        ...,
        min_length=1,
        max_length=MAX_ITEM_ID_BYTES,
        description=f"The host's id of the document, at most {MAX_ITEM_ID_BYTES} bytes.",
    )
    revision: str = Field(
        ...,
        max_length=MAX_ITEM_ID_BYTES,
        description=f"The host's revision of the document, at most {MAX_ITEM_ID_BYTES} bytes.",
    )
    text_sha256: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="The SHA-256 of the document's text as UTF-8, lower-case hex.",
    )
    title: str = Field(
        ...,
        max_length=4096,
        description=f"The document's title; stored without control characters, cut at "
        f"{MAX_TITLE_CHARS} characters.",
    )
    source_link: str = Field(
        "",
        max_length=2048,
        description="An https link to the document at the host, with no user name; '' for none.",
    )
    mime_type: str = Field(
        ...,
        pattern=r"^text/(plain|markdown)$",
        description="What the text is: text/plain or text/markdown.",
    )
    modified_at: str = Field(
        "",
        max_length=MAX_DATE_CHARS,
        description="When the host last changed the document, ISO 8601 with an offset; "
        "'' for unknown, and not stored when before 1970 or from 2100 on.",
    )
    created_at: str = Field(
        "",
        max_length=MAX_DATE_CHARS,
        description="When the host created the document, ISO 8601 with an offset; '' for "
        "unknown, and not stored at the epoch instant, before 1970 or from 2100 on.",
    )
    source_author: str = Field(
        "",
        max_length=512,
        description="Who created the document at the host, as a display name; stored on one "
        f"line cut at {MAX_AUTHOR_CHARS} characters, and not stored when it holds an email "
        "address.",
    )
    tags: list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_TAG_CHARS)]] = Field(
        default_factory=list,
        max_length=MAX_TAGS,
        description=f"The reader's tags, at most {MAX_TAGS} of 1-{MAX_TAG_CHARS} characters "
        "each; one that starts with `source:`, `source-id:` or `source-kind:` is refused as "
        "invalid input.",
    )
    payload: str = Field(
        ...,
        max_length=MAX_PAYLOAD_CHARS,
        description="The document's text (`identity`), or base64 of one gzip member of it "
        f"(`gzip`), at most {MAX_PAYLOAD_CHARS:,} characters; a longer payload is refused as "
        "invalid input.",
    )
    payload_encoding: str = Field("identity", description="How `payload` carries the text.")
    access: AccessListIn | None = Field(
        None,
        description="Who may read the document, as the upstream listed it: required on a "
        "mirrored source, refused on a namespace source.",
    )
    labels: list[LabelName] | None = Field(
        None,
        max_length=LABELS_MAX,
        description="Namespaces the document's content came from beyond the run's reads; "
        "[] for content from outside Loom. Default none, read as []; a source that carries "
        "content built from Loom reads refuses a document that sends neither this nor "
        "derived_from_run.",
    )
    derived_from_run: str = Field(
        "",
        max_length=128,  # as `LabelFields.derived_from_run`
        description="A run whose recorded reads the document derives from; they join its "
        "label. Default none.",
    )
    links: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=ENTRY_LINKS_MAX,
        fail_fast=True,
        description=f"Links the document declares, at most {ENTRY_LINKS_MAX}: each "
        "`{relation, target, attributes}`, with string attributes. A malformed one is not "
        "kept and is counted in `links_invalid`. Default none.",
    )
    facets: dict[str, Any] = Field(
        default_factory=dict,
        max_length=ENTRY_FACETS_MAX,
        fail_fast=True,
        description=f"The document's facet values by field, at most {ENTRY_FACETS_MAX} "
        "fields of string lists. A malformed value is not kept and is counted in "
        "`facets_invalid`. Default none.",
    )
    moved_from: str = Field(
        "",
        max_length=MAX_ITEM_ID_BYTES,
        description="The id the host listed the document at before moving it to `document_id` "
        "('' for none): while the source holds a copy there, the source's first-run window "
        "does not keep the document out.",
    )


class KnowledgeSourceWorkerPutInput(KnowledgeSourceWorkerDocument, _TurnCall):
    """Upload one document of a claimed source: its text becomes the source's copy of
    `document_id`, an imported document every reader of the namespace can search. The
    claim must be current: 409 CLAIM_LOST otherwise, and for any caller but the source's
    worker subject. `status` says what happened: `stored`; `unchanged` (the stored copy
    is searchable and has this title and text: at this revision, compared with spacing,
    line breaks and compatibility characters folded, nothing is written; at another one,
    compared character for character and with the same tags, its document row alone,
    naming this revision); `too_large` (the text is over 4,000,000 bytes); `over_cap` (a
    new document, and the source is at its `max_documents`); `over_budget` (the model
    gateway refused the embedding call for the namespace's identity). Only `stored`
    embeds the text and writes chunks. 409 SOURCE_ADDRESS_TAKEN when a
    document another writer made is at the copy's address. The copy carries the three
    tags that mark it as its source's (`source-kind:design_doc`, `source:<name>`,
    `source-id:<id>`) and after them the upload's `tags`. On a mirrored source (the
    claim's `access`) the copy is stored in the namespace's mirror, read by the readers
    `access` admits, and a document without `access`, or with one this server cannot
    store, is not stored and answers `access_missing` with its `reason`; at the same
    revision, text and tags, a changed list, or one older than half the turn's
    `permission_lag_bound_s`, rewrites the document row alone and answers `unchanged`. On
    a namespace source `access` is refused as invalid input. A turn whose `qualify` names
    `revision` puts the access probe alone: any other document is refused as invalid
    input with `reason` `revision_turn`. The well-formed `links` and `facets` are kept
    with the copy, and the answer counts the others (`links_invalid`, `facets_invalid`)
    and what the copy's derive did not store (`links_invalid`, `links_refused`,
    `links_capped`, `facets_dropped`).

    Once the claim's `server_features` lists `originals`, a put may carry a file instead
    of text (`payload_kind` `original`), uploaded first with POST /v1/knowledge.upload
    under the claim (`?source=<name>` and the claim in the `X-Loom-Source-Claim` header),
    or a transcript in Loom's transcript JSON (`transcript`); before that, such a put is
    refused 503 `rollout_incomplete`. An original sent with no `upload_id` asks whether
    its bytes are needed: `unchanged` (the copy was read from the same bytes; at another
    revision or list its row alone is written again), `stored` (the copy was read from the
    same bytes and its text is written again under the put's new title, or its new tags
    at another revision, with no new extraction; `over_budget` when the model gateway
    refuses that write's embedding),
    `queued` (a transcription of them is waiting), `upload_required` (upload them, then
    put again with the `upload_id`), or `no_extractor`, `too_large`, `over_cap`,
    `extraction_failed` (a transcription of the same bytes ended failed or cancelled and is
    not submitted again yet, its code as `reason`; a code a raised bound or the day's wait
    lets through is queued again) and `access_missing`, none of which an upload changes.
    With the `upload_id`, a document format is extracted in the put and stored with the
    file as its original (`stored`, `extraction_failed` with the extractor's code,
    `extractor_unavailable`: put again later), an audio or video format is queued for
    transcription (`queued`) and its transcript stored as the copy once it is ready, and
    an upload whose size or SHA-256 is not the put's answers `object_mismatch`, storing
    nothing. `format` names the format the file is read as."""

    model_config = _PRIVATE

    payload_kind: PayloadKind = Field(
        "text",
        description="What the put carries: `text` (the document's text in `payload`), "
        "`original` (a file named by `filename` and `media_type`, uploaded under the claim "
        "as `upload_id`; with no `upload_id` the put only says whether its bytes are "
        "needed) or `transcript` (Loom's transcript JSON in `payload`).",
    )
    text_sha256: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="The SHA-256 of the document's text, or of the transcript JSON, as "
        "UTF-8, lower-case hex; required with `text` and `transcript`.",
    )
    mime_type: str = Field(
        "",
        pattern=r"^(text/(plain|markdown))?$",
        description="What the text is: text/plain or text/markdown; required with `text` "
        "and refused with the other kinds.",
    )
    payload: str = Field(
        "",
        max_length=MAX_PAYLOAD_CHARS,
        description="The document's text, or the transcript JSON (`identity`), or base64 of "
        f"one gzip member of it (`gzip`), at most {MAX_PAYLOAD_CHARS:,} characters; a longer "
        "payload is refused as invalid input. Required with `text` and `transcript`.",
    )
    payload_encoding: Literal["identity", "gzip"] = Field(
        "identity", description="How `payload` carries the text."
    )
    upload_id: str = Field(
        "",
        pattern=r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?$",
        description="With `original`: the `upload_id` a claim upload answered; '' asks "
        "whether the bytes are needed.",
    )
    filename: str = Field(
        "",
        max_length=255,
        description="With `original`: the file's name, which names its format with `media_type`.",
    )
    media_type: str = Field("", max_length=255, description="With `original`: its media type.")
    content_sha256: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="With `original`: the SHA-256 of the file's bytes, lower-case hex.",
    )
    size_bytes: int = Field(
        0, ge=0, le=2**41, description="With `original`: the file's size in bytes."
    )
    started_at: str = Field(
        "",
        max_length=MAX_DATE_CHARS,
        description="With an audio or video `original`: when the recording started, ISO "
        "8601 with an offset; '' for unknown.",
    )
    recording_link: str = Field(
        "",
        max_length=2048,
        description="With an audio or video `original`: an https link to the recording; "
        "'' for none.",
    )
    participants: list[KnowledgeMediaParticipant] = Field(
        default_factory=list,
        max_length=MAX_PARTICIPANTS,
        fail_fast=True,
        description=f"With an audio or video `original`: the people in the recording, at "
        f"most {MAX_PARTICIPANTS:,}; they fill the transcript's participant list and are "
        "never tied to a speaker the transcriber labelled.",
    )
    budget_want_rps: float | None = _want_rps()
    rate_limit_answers: list[KnowledgeSourceWorkerRateLimitAnswer] = _rate_limit_answers()

    @model_validator(mode="after")
    def _per_kind(self) -> KnowledgeSourceWorkerPutInput:
        # Each message names the field, never its value.
        kind = self.payload_kind
        required, refused = _PUT_FIELDS[kind]
        for name in required:
            if not getattr(self, name):
                raise ValueError(f"{name}: required with payload_kind `{kind}`")
        # A text may be empty, but is sent, as before the field had a default.
        if kind == "text" and "payload" not in self.model_fields_set:
            raise ValueError("payload: required with payload_kind `text`")
        for name in refused:
            if getattr(self, name):
                raise ValueError(f"{name}: not sent with payload_kind `{kind}`")
        return self


# The fields of an original, which a put of text or of a transcript sends none of.
_ORIGINAL_FIELDS = (
    "upload_id",
    "filename",
    "media_type",
    "content_sha256",
    "size_bytes",
    "started_at",
    "recording_link",
    "participants",
)
# By `payload_kind`: the fields a put requires, and those it refuses.
_PUT_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "text": (("text_sha256", "mime_type"), _ORIGINAL_FIELDS),
    "original": (
        ("filename", "media_type", "content_sha256", "size_bytes"),
        ("payload", "text_sha256", "mime_type"),
    ),
    "transcript": (("payload", "text_sha256"), ("mime_type", *_ORIGINAL_FIELDS)),
}


class KnowledgeSourceWorkerPutOutput(BaseModel):
    # `stored`, `unchanged`, `too_large`, `over_cap`, `over_budget` or `access_missing`,
    # and with an original or a transcript `queued`, `upload_required`, `object_mismatch`,
    # `no_extractor`, `extraction_failed` or `extractor_unavailable`.
    status: str
    # With `stored` and `unchanged`: the copy's address in the namespace, or in its mirror.
    source_uri: str = ""
    # With `access_missing`: `absent`, `too_many_entries` or `checked_at`; with
    # `extraction_failed`: the extractor's or the transcriber's code. Left out of every
    # other answer, so a worker that sends no list reads the answer it read before.
    reason: str = Field(default="", exclude_if=lambda reason: not reason)
    # With an original: the format the server reads it as. Left out of every other answer.
    format: str = Field(default="", exclude_if=lambda fmt: not fmt)
    # The upload's declared links not kept, malformed or over a bound, and its copy's
    # links its derive held back (`item_links.HELD_BACK`) or whose attribute or address
    # the write found not of its type.
    links_invalid: int = 0
    # The upload's declared facet values not kept: malformed, or over a bound.
    facets_invalid: int = 0
    # Its copy's links the relation registry refused, by reason, such as `relation_unknown`.
    links_refused: dict[str, int] = Field(default_factory=dict)
    # Its copy's links past the per-item cap (LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX).
    links_capped: int = 0
    # Its copy's facet values not stored: one its rule's type could not read or past a
    # bound, or one declared under a field no facet rule's id names.
    facets_dropped: int = 0
    # With `budget_want_rps`: the turn's renewed share.
    budget: KnowledgeSourceWorkerBudget | None = _share()


BATCH_ENTRIES_MAX = 500  # not a setting: the put_batch op's wire contract
# Bytes of text, inflated or extracted, one put_batch reads at most, an entry's answered
# without a write included: eight texts at the live bound. A gzip payload inflates far
# past its size, and a call holds every text it writes until its one write.
BATCH_TEXT_BYTES_MAX = 32_000_000  # not a setting: the put_batch op's wire contract
# Documents of a type the extractor converts that one put_batch carries at most: bounds
# the extraction one call waits for.
BINARY_ENTRIES_MAX = 4  # not a setting: the put_batch op's wire contract


class KnowledgeSourceWorkerBatchEntry(KnowledgeSourceWorkerDocument):
    """One document of a put_batch: a put's fields, its text as a put sends it, or the
    bytes of a document type the extractor converts."""

    text_sha256: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="The SHA-256 of the document's text as UTF-8, or of the file's bytes for "
        "a document type, lower-case hex.",
    )
    mime_type: str = Field(
        ...,
        max_length=127,
        pattern=r"^(text/(plain|markdown)|application/[a-z0-9][a-z0-9.+-]{0,100})$",
        description="What the payload is: text/plain or text/markdown, or a document type "
        "the extractor converts (such as application/pdf), sent as base64.",
    )
    payload: str = Field(
        ...,
        max_length=MAX_PAYLOAD_CHARS,
        description="The document's text (`identity`), base64 of one gzip member of it "
        "(`gzip`), or base64 of the file's bytes (`base64`), at most "
        f"{MAX_PAYLOAD_CHARS:,} characters; a longer payload is refused as invalid input.",
    )
    payload_encoding: Literal["identity", "gzip", "base64"] = Field(
        "identity",
        description="How `payload` carries the document: identity or gzip for a text type, "
        "base64 of the file's bytes for a document type.",
    )

    @model_validator(mode="after")
    def _encoding_fits_type(self) -> KnowledgeSourceWorkerBatchEntry:
        if (self.mime_type in MIME_TYPES) == (self.payload_encoding == "base64"):
            raise ValueError(
                "payload_encoding: base64 for a document type, identity or gzip for a text type"
            )
        return self


class KnowledgeSourceWorkerPutBatchInput(_TurnCall):
    """Upload 1-500 documents of a claimed source in one call, each decided as a put
    decides one. The entries are taken in order, each written whole or not at all, and the
    call stops at the first entry that fails: `results` holds one status per entry, in
    order. The statuses are put's (`stored`, `unchanged`, `too_large`, `over_cap`,
    `over_budget`, `access_missing`), `no_extractor` (no extractor of the deployment
    converts the document type, or the one it goes to refuses the server's credential)
    and `extraction_failed` (with the extractor's code as `reason`) for a document type,
    `failed` for the entry that stopped the batch, with `error_code` (the code a put of
    it alone would be refused with; `BATCH_SPLIT` when the embedder refused a window of
    several entries as too long, or when the texts of the entries up to it pass
    32,000,000 bytes: send it and the rest in smaller batches; and a dependency's code
    (the extractor, the embedder or a store) with `retry_after_s`) and, but for
    `BATCH_SPLIT`, the class of that failure in `category` and `retryable`, and
    `not_attempted` for every entry after it, which nothing wrote. A copy that holds the
    entry's text under another revision, or a list due a refresh, is written whole and
    answers `stored`, where a put rewrites its row alone and answers `unchanged`. A
    document type whose stored copy holds the same bytes, revision and title answers
    `unchanged` and is not extracted. Send each call with an Idempotency-Key
    (`_idempotency_key` over MCP) that names this batch of this turn: a call sent again
    with its key answers what the first answered and writes nothing. 409 CLAIM_LOST when
    the claim is not current before any entry is answered, and for any caller but the
    source's worker subject."""

    model_config = _PRIVATE

    entries: list[KnowledgeSourceWorkerBatchEntry] = Field(
        ...,
        min_length=1,
        max_length=BATCH_ENTRIES_MAX,
        fail_fast=True,
        description=f"1-{BATCH_ENTRIES_MAX} documents, at most {BINARY_ENTRIES_MAX} of a "
        "document type, each document id once.",
    )

    @model_validator(mode="after")
    def _bounds(self) -> KnowledgeSourceWorkerPutBatchInput:
        if sum(e.mime_type not in MIME_TYPES for e in self.entries) > BINARY_ENTRIES_MAX:
            raise ValueError(f"entries: at most {BINARY_ENTRIES_MAX} of a document type a call")
        if len({e.document_id for e in self.entries}) != len(self.entries):
            raise ValueError("entries: a document id is named twice")
        return self


class KnowledgeSourceWorkerBatchResult(BaseModel):
    # Put's `stored`, `unchanged`, `too_large`, `over_cap`, `over_budget` or
    # `access_missing`; a document type's `no_extractor` or `extraction_failed`; `failed`
    # for the entry that ended the batch, and `not_attempted` for each entry after it.
    status: str
    # With `stored` and `unchanged`: the copy's address in the namespace, or in its mirror.
    source_uri: str = ""
    # With `access_missing`: `absent`, `too_many_entries` or `checked_at`; with
    # `extraction_failed`: the extractor's code; with `failed`: the error's reason, when it
    # names one.
    reason: str = ""
    # With `failed`: the code that stopped the batch.
    error_code: str = ""
    # With `failed`: seconds to wait before sending the entry again; 0 for no wait.
    retry_after_s: int = 0
    # With `failed`: whose move the failure is, as an error with that code is classed:
    # `input`, `auth`, `capacity`, `dependency`, `configuration` or `internal`; a
    # dependency that cannot answer now is `dependency` whatever its code. '' with
    # `BATCH_SPLIT`, the worker's cue to send smaller batches and no error a caller sees,
    # which has no class.
    category: str = ""
    # With `failed`: whether the entry sent again unchanged can succeed later, after
    # `retry_after_s` when that is above 0.
    retryable: bool = False
    # The entry's declared links not kept, malformed or over a bound, and its copy's
    # links its derive held back (`item_links.HELD_BACK`) or whose attribute or address
    # the write found not of its type.
    links_invalid: int = 0
    # The entry's declared facet values not kept: malformed, or over a bound.
    facets_invalid: int = 0
    # Its copy's links the relation registry refused, by reason, such as `relation_unknown`.
    links_refused: dict[str, int] = Field(default_factory=dict)
    # Its copy's links past the per-item cap (LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX).
    links_capped: int = 0
    # Its copy's facet values not stored: one its rule's type could not read or past a
    # bound, or one declared under a field no facet rule's id names.
    facets_dropped: int = 0


class KnowledgeSourceWorkerPutBatchOutput(BaseModel):
    # One result per entry, in the order sent.
    results: list[KnowledgeSourceWorkerBatchResult] = Field(default_factory=list)


class KnowledgeSourceWorkerRenewInput(BaseModel):
    """Renew a claimed turn's share of its source's upstream budget, and report the
    rate-limit answers the turn met since its last exchange. A worker calls it when its
    share is due for renewal and no other exchange is: it writes no turn state and holds
    no lock of the namespace. The claim must be current: 409 CLAIM_LOST otherwise, and for
    any caller but the source's worker subject."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    budget_want_rps: float = Field(
        ...,
        gt=0,
        le=WANT_RPS_MAX,
        description="The reader steps a second the turn could use; the answer's `budget` "
        "is the share it may spend.",
    )
    rate_limit_answers: list[KnowledgeSourceWorkerRateLimitAnswer] = _rate_limit_answers()


class KnowledgeSourceWorkerRenewOutput(BaseModel):
    # The registration's id.
    source_id: str
    # The turn's renewed share.
    budget: KnowledgeSourceWorkerBudget


class KnowledgeSourceWorkerIdentityUser(BaseModel):
    """One upstream user of a source."""

    model_config = _PRIVATE

    id: str = Field(..., min_length=1, max_length=256, description="The upstream user id.")
    name: str = Field("", max_length=256, description="The user's display name.")
    email: str = Field("", max_length=IDENTITY_EMAIL_MAX, description="The user's email address.")
    email_verified: bool = Field(
        False,
        description="Whether the upstream verified `email`: only a verified address becomes "
        "a match value of the user's entity record.",
    )
    emails: list[_Member] = Field(
        default_factory=list,
        max_length=IDENTITY_USER_EMAILS_MAX,
        fail_fast=True,
        description="The org identity source only: the user's other addresses, which become "
        "verified aliases of the person whose account holds the verified `email`. Ignored "
        "on any other source.",
    )
    active: bool = Field(
        True,
        description="The org identity source only: false for a user the directory lists as "
        "deactivated.",
    )


class KnowledgeSourceWorkerIdentityGroup(BaseModel):
    """One upstream group of a source and its members."""

    model_config = _PRIVATE

    id: str = Field(
        ...,
        min_length=1,
        max_length=IDENTITY_GROUP_ID_MAX,
        description="The group's name as the source's access lists name it.",
    )
    members: list[_Member] = Field(
        default_factory=list,
        max_length=GROUP_MEMBERS_MAX,
        fail_fast=True,
        description=f"The verified emails of the group's members, at most {GROUP_MEMBERS_MAX}, "
        f"each at most {IDENTITY_EMAIL_MAX} characters; a member without one is left out.",
    )
    complete: bool = Field(
        True,
        description="Whether every member was read; a group sent incomplete admits nobody.",
    )
    display_name: str = Field(
        "",
        max_length=256,
        description="The org identity source only: the group's display name, which no access "
        "list entry is matched by.",
    )
    emails: list[_Member] = Field(
        default_factory=list,
        max_length=IDENTITY_GROUP_EMAILS_MAX,
        fail_fast=True,
        description="The org identity source only: the group's own addresses, by which an "
        "access list entry is matched where the directory is declared authoritative.",
    )
    member_groups: list[_GroupId] = Field(
        default_factory=list,
        max_length=IDENTITY_GROUP_EDGES_MAX,
        fail_fast=True,
        description="The org identity source only: the ids of the groups this group holds, "
        "whose members become its members within the nesting depth bound.",
    )


def _bounded_members(
    groups: list[KnowledgeSourceWorkerIdentityGroup],
) -> list[KnowledgeSourceWorkerIdentityGroup]:
    if sum(len(group.members) for group in groups) > IDENTITY_MEMBERS_MAX:
        raise ValueError(f"groups: at most {IDENTITY_MEMBERS_MAX} members in all")
    if sum(len(group.member_groups) for group in groups) > IDENTITY_MEMBERS_MAX:
        raise ValueError(f"groups: at most {IDENTITY_MEMBERS_MAX} held groups in all")
    return groups


class KnowledgeSourceWorkerPutIdentitiesInput(BaseModel):
    """Send one page of a claimed identity turn: the source's users become entity records
    of its `identity_kind` in its namespace, a verified email the one contact match value,
    and on a mirrored source each group's members are stored with the turn's start as the
    time they were read, so an access list that names the group admits them while that
    time is within the source's permission_lag_bound_s. Pages carry `seq` 1, 2, ...; a
    page whose `seq` already landed writes nothing. The page with `done` ends the turn
    and counts the readers in more of the source's groups than the deployment allows,
    whom a group entry no longer admits there; with `complete` (every user and group was
    sent and none failed) it first retires the groups this turn did not send. Until a
    source's first count, no group entry of the source admits anyone. The claim must be a
    current identity claim: 409 CLAIM_LOST otherwise, and for any caller but the source's
    worker subject."""

    model_config = _PRIVATE

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace of the claimed source.")
    name: str = Field(..., max_length=64, description="The claimed source's name.")
    claim: str = Field(..., max_length=256, description="The claim the turn was answered with.")
    seq: int = Field(..., ge=1, le=1_000_000, description="The page's number in the turn, from 1.")
    users: list[KnowledgeSourceWorkerIdentityUser] = Field(
        default_factory=list,
        max_length=IDENTITY_USERS_MAX,
        description=f"The page's users, at most {IDENTITY_USERS_MAX}.",
    )
    groups: Annotated[
        list[KnowledgeSourceWorkerIdentityGroup], AfterValidator(_bounded_members)
    ] = Field(
        default_factory=list,
        max_length=IDENTITY_GROUPS_MAX,
        description=f"The page's groups, at most {IDENTITY_GROUPS_MAX}, with at most "
        f"{IDENTITY_MEMBERS_MAX} members in all.",
    )
    done: bool = Field(False, description="The turn's last page.")
    complete: bool = Field(
        False, description="With `done`: every user and group of the source was sent."
    )
    error: str = Field(
        "",
        max_length=64,
        description="With `done`: why the turn ended early, one of the commit op's error "
        "codes or `no_identity_reader`; empty for none.",
    )
    budget_want_rps: float | None = _want_rps()
    rate_limit_answers: list[KnowledgeSourceWorkerRateLimitAnswer] = _rate_limit_answers()


class KnowledgeSourceWorkerPutIdentitiesOutput(BaseModel):
    # `ok`.
    status: str = "ok"
    # `ok`; `kind_unknown`: the namespace defines no entity kind of the source's
    # `identity_kind`, so no user was recorded; `records_pending`: entity records cannot be
    # written now, so no user was recorded and the next turn sends them again.
    users_status: str = "ok"
    # Users recorded as entity records.
    users_written: int = 0
    # Users already recorded as sent, so not written again.
    users_unchanged: int = 0
    # Users sent without an email the upstream verified, whatever was written for them: a
    # record written for one has no contact match value.
    users_unverified: int = 0
    # Users refused, each counted once whatever the reason.
    users_refused: int = 0
    # Groups stored, with their members or with none.
    groups_written: int = 0
    # Groups stored with no member, because they were sent incomplete, or not stored,
    # because they passed the bound on one source's groups, had a blank id or repeated an
    # id of the page; each counted once.
    groups_incomplete: int = 0
    # Groups not stored, because the source's copies are not mirrored.
    groups_skipped: int = 0
    # Groups a complete turn's last page retired, because the turn did not send them.
    groups_retired: int = 0
    # With `done`: seconds until the source's next turn of either kind may start.
    next_due_s: int = 0
    # With `budget_want_rps`: the turn's renewed share.
    budget: KnowledgeSourceWorkerBudget | None = _share()
