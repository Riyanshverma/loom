"""Source worker setup: for a collection administrator, the operator's provisioned
profiles and the collection's approval of one; for a collection member, the approved
profiles with their own account on each, linking that account, and linking it to a
team worker source, reading what the server behind it supports, and disconnecting it;
for a collection writer, listing or searching that account's resources, and previewing
and registering a worker source on it."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from server.core.read_envelope import AudienceEcho, AudienceInput
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_setup import (
    MAX_LISTING_QUERY_CHARS,
    MAX_SETUP_RESOURCES,
    MAX_WORKER_PROFILE_PAGE,
    ReaderPolicy,
    checked_worker_selection,
    listing_cursor,
    listing_query,
)
from server.knowledge.domain.mcp_worker_source import NO_DECLARATION, WorkerMode
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume
from server.tracker.domain.sources import SOURCE_NAME_RE

_ScopeName = Annotated[str, StringConstraints(min_length=1, max_length=255)]
# A sign-in subject or email: Postgres text cannot hold a control character.
_Subject = Annotated[
    str, StringConstraints(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")
]
_ProfileDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# The registry's source name rule, already in its stored form.
_SourceName = Annotated[str, StringConstraints(pattern=f"^{SOURCE_NAME_RE.pattern}$")]
_MAX_GENERATION = 2**63 - 1  # not a setting: the approval and account tables' bigint


def _bigint(value: str) -> str:
    if int(value) > _MAX_GENERATION:
        raise ValueError("beyond any generation")
    return value


# A Postgres bigint as exact decimal text, which a JSON number cannot carry past 2**53.
_Generation = Annotated[
    str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(_bigint)
]
_PositiveGeneration = Annotated[
    str, StringConstraints(pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(_bigint)
]


class WorkerProfileCursor(BaseModel):
    """Position in an organization's ordered profile list."""

    worker_id: UUID = Field(description="Worker of the last profile on the previous page.")
    profile_digest: _ProfileDigest = Field(description="Digest of that profile.")


class WorkerProfilesInput(BaseModel):
    """List provisioned source worker profiles and their current collection approval."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection whose approvals are read.")
    limit: Annotated[int, Field(ge=1, le=MAX_WORKER_PROFILE_PAGE, strict=True)] = Field(
        default=20, description="Profiles per page, 1 to 50; 20 by default."
    )
    after: WorkerProfileCursor | None = Field(
        default=None, description="The previous page's `next_page`; omit for the first page."
    )


class WorkerProfileFields(BaseModel):
    """What the operator states a profile's field profile lets leave the worker."""

    keep: list[str] = Field(description="Paths of a record the worker keeps; no other leaves.")
    redact: list[str] = Field(
        description="Kept paths redacted before a record leaves, each `<path>: <form>`: domain "
        "(an email address's domain), mask (`masked`) or drop (deleted)."
    )


class WorkerSpecDataSet(BaseModel):
    """One data set of a worker profile's spec, as its newest qualification report in the
    collection proves it."""

    name: str = Field(description="The data set's name; `documents` for a document source.")
    declared_words: list[str] = Field(
        description="The capability words the spec claims for the data set."
    )
    ceiling: str = Field(
        description="The highest mode the proven words allow: none, live, cache, rolling or "
        "index; `none` when nothing is proven."
    )


class WorkerSpecSummary(BaseModel):
    """What a worker profile's spec is proven to do, read from the newest qualification
    report of its digest stored on a source of this collection. Another collection's
    reports are never read."""

    api_version: str = Field(
        "",
        description="The upstream API version the spec's mapping was reviewed against, as "
        "the report names it; empty for none.",
    )
    transport: Literal["http", "mcp"] = Field(
        description="How the profile's reader asks the upstream: HTTP requests, or the tools "
        "of a protocol server."
    )
    ceiling: str = Field(description="The highest ceiling of the spec's data sets.")
    data_sets: list[WorkerSpecDataSet] = Field(description="The spec's data sets.")
    qualified_at: datetime | None = Field(
        None, description="When the report's qualification ran, ISO UTC."
    )


class WorkerProfileChoice(BaseModel):
    worker_id: UUID = Field(description="Opaque worker identifier.")
    profile_digest: _ProfileDigest = Field(description="Opaque profile digest.")
    provisioned_modes: list[WorkerMode] = Field(
        description="Modes the operator allows; empty for an approval of a removed profile."
    )
    approved_modes: list[WorkerMode] = Field(description="Modes the collection approves.")
    provisioned_team_access: bool = Field(description="Whether the operator allows team reads.")
    approved_team_access: bool = Field(description="Whether the collection approves team reads.")
    enrollment_configured: bool = Field(description="Whether the worker can enroll accounts.")
    approval_active: bool = Field(
        description="Whether a stored approval is active, even if the provision allows none of it."
    )
    approval_generation: _Generation = Field(
        description="Exact decimal approval generation to send when changing it; 0 is none."
    )
    fields: WorkerProfileFields | None = Field(
        default=None,
        description="The operator's statement of the profile's field profile, as the worker "
        "computes it from its configuration: shown, never enforced, since the worker applies "
        "its own. Null when the operator states none, and for a profile it no longer provisions.",
    )
    spec: WorkerSpecSummary | None = Field(
        default=None,
        description="What the profile's spec is proven to do, from the newest qualification "
        "report of its digest on a source of this collection, its ceiling judged for that "
        "source. Null when no source here holds one, or when the reports cannot be read; "
        "then the answer's `degraded` names `spec_unread`.",
    )


class WorkerProfilesOutput(BaseModel):
    status: Literal["ok", "denied", "unavailable"] = Field(
        description=(
            "`ok` carries the page; `denied` when the caller cannot set up this collection;"
            " `unavailable` when the deployment provisions no source workers." + NO_DECLARATION
        )
    )
    profiles: list[WorkerProfileChoice] = Field(
        default_factory=list,
        description="Provisioned profiles and approvals of removed ones, by worker and digest.",
    )
    next_page: WorkerProfileCursor | None = Field(
        default=None, description="Cursor of the next page; none on the last."
    )


class WorkerAccountsInput(ReplyResume):
    """List the worker profiles the collection approves, with the caller's own account."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection whose approved profiles are read.")
    limit: Annotated[int, Field(ge=1, le=MAX_WORKER_PROFILE_PAGE, strict=True)] = Field(
        default=20, description="Profiles per page, 1 to 50; 20 by default."
    )
    after: WorkerProfileCursor | None = Field(
        default=None, description="The previous page's `next_page`; omit for the first page."
    )


class WorkerAccountChoice(BaseModel):
    worker_id: UUID = Field(description="Opaque worker identifier.")
    profile_digest: _ProfileDigest = Field(description="Opaque profile digest.")
    approved_modes: list[WorkerMode] = Field(
        description="Modes the collection approves that the operator still allows."
    )
    approved_team_access: bool = Field(
        description="Whether the collection approves team reads that the operator still allows."
    )
    enrollment_configured: bool = Field(description="Whether the worker can enroll accounts.")
    authorization: Literal["person", "operator"] = Field(
        description=(
            "Who creates an account on this profile: `person`, by connecting it in a browser;"
            " `operator`, by provisioning a connection to enroll."
        )
    )
    connect_url: str | None = Field(
        default=None,
        description=(
            "Where a person connects their account for a `person` profile; none otherwise."
        ),
    )
    account_linked: bool = Field(
        description="Whether the caller has a linked account on this profile here."
    )
    connection_id: UUID | None = Field(
        default=None,
        description=(
            "The caller's account on this profile: the linked one written last, else the one"
            " written last; none without one."
        ),
    )
    connection_generation: _Generation = Field(
        description="Exact decimal generation of that account; 0 when there is none."
    )


class WorkerAccountsOutput(BaseModel):
    status: Literal["ok", "denied", "unavailable"] = Field(
        description=(
            "`ok` carries the page; `denied` when the caller cannot read this collection's"
            " worker setup; `unavailable` when the deployment provisions no source workers."
            + NO_DECLARATION
        )
    )
    profiles: list[WorkerAccountChoice] = Field(
        default_factory=list,
        description="Approved, still provisioned profiles, by worker and digest.",
    )
    next_page: WorkerProfileCursor | None = Field(
        default=None, description="Cursor of the next page; none on the last."
    )


class WorkerApproveInput(BaseModel):
    """Set or revoke the collection's approval of one provisioned worker profile."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the approval belongs to.")
    worker_id: UUID = Field(description="Worker of the profile, as the profile list names it.")
    profile_digest: _ProfileDigest = Field(description="Digest of the profile.")
    modes: list[WorkerMode] = Field(
        max_length=3, description="Modes to approve; an empty list revokes the approval."
    )
    team_access: bool = Field(
        default=False, description="Approve team reads; needs at least one mode."
    )
    expected_generation: _Generation = Field(
        description="The `approval_generation` last read; 0 creates the first approval."
    )


class WorkerApproveOutput(BaseModel):
    status: Literal["ok", "denied", "stale", "unavailable"] = Field(
        description=(
            "`ok` carries the new generation; `stale`: the approval changed since it was"
            " read, so read it again and retry; `denied`: the caller cannot make this"
            " change; `unavailable`: no source workers are provisioned." + NO_DECLARATION
        )
    )
    approval_generation: _Generation | None = Field(
        default=None, description="The approval's new generation when `status` is `ok`."
    )


class WorkerEnrollInput(BaseModel):
    """Link the caller's own operator-provisioned worker account to an approved profile."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection whose approval the account serves.")
    worker_id: UUID = Field(description="Worker of the approved profile, as the operator names it.")
    profile_digest: _ProfileDigest = Field(description="Digest of the approved profile.")
    connection_id: UUID = Field(
        description="Opaque ID of the caller's worker account, as the operator gave it."
    )
    connection_generation: _PositiveGeneration = Field(
        description="Exact decimal generation of that account, as the operator gave it."
    )


class WorkerEnrollOutput(BaseModel):
    status: Literal["ok", "denied", "overloaded", "timeout", "unavailable"] = Field(
        description=(
            "`ok`: the account is linked; `denied`: it cannot be linked here; `overloaded`"
            " (enrollment busy) and `timeout` may be retried; `unavailable`: this"
            " collection's profile cannot enroll accounts now." + NO_DECLARATION
        )
    )
    connection_id: UUID | None = Field(
        default=None, description="The linked account's opaque ID when `status` is `ok`."
    )
    connection_generation: _Generation | None = Field(
        default=None, description="Its exact decimal generation when `status` is `ok`."
    )


class WorkerLinkInput(BaseModel):
    """Link the caller's own enrolled worker account to a collection's team worker source."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the source is registered in.")
    name: _SourceName = Field(description="Name of the team worker source to read.")
    connection_id: UUID = Field(
        description=(
            "Opaque ID of the caller's worker account enrolled in this collection, on the"
            " source's worker and profile."
        )
    )


class WorkerLinkOutput(BaseModel):
    status: Literal["ok", "denied", "overloaded", "unavailable"] = Field(
        description=(
            "`ok`: the caller reads the source live through that account; `denied`: the"
            " caller, the source or the account cannot be linked here; `overloaded`: a"
            " writer holds a row it reads, so retry; `unavailable`: the deployment has no"
            " source workers or serves no team reads." + NO_DECLARATION
        )
    )
    link_generation: _Generation | None = Field(
        default=None, description="Exact decimal generation of the link when `status` is `ok`."
    )


class WorkerUnlinkInput(BaseModel):
    """Unlink a reader's worker account from a worker source.

    The caller's own link, or, for a collection administrator, any reader's."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the source is registered in.")
    name: _SourceName = Field(description="Name of the worker source.")
    reader: _Subject | None = Field(
        default=None,
        description=(
            "Any verified spelling of the reader to unlink (sign-in subject or email); omit"
            " for the caller. Another reader needs a collection administrator."
        ),
    )


class WorkerUnlinkOutput(BaseModel):
    status: Literal["ok", "denied", "overloaded", "unavailable"] = Field(
        description=(
            "`ok`: none of the links the caller may end is active, whether or not one was"
            " removed;"
            " `denied`: the caller cannot unlink that reader here, or no worker source has"
            " the name; `overloaded`: another write to the link landed first, so retry;"
            " `unavailable`: no source workers are provisioned." + NO_DECLARATION
        )
    )


class WorkerDisconnectInput(BaseModel):
    """Disconnect the caller's own worker accounts on one profile of a collection.

    Loom stops reading through them at once; the worker then deletes a token the caller
    authorized. No stored copy is deleted."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the accounts are linked in.")
    worker_id: UUID = Field(description="Worker of the profile, as the accounts list names it.")
    profile_digest: _ProfileDigest = Field(description="Digest of the profile.")


class WorkerDisconnectOutput(BaseModel):
    status: Literal["ok", "denied", "overloaded", "unavailable"] = Field(
        description=(
            "`ok`: Loom reads through none of the caller's accounts on the profile;"
            " `denied`: the caller cannot disconnect here; `overloaded`: a writer holds an"
            " account row, so retry; `unavailable`: no source workers are provisioned."
            + NO_DECLARATION
        )
    )
    accounts: int = Field(
        default=0,
        description="The caller's accounts found on the profile here, active or not.",
    )
    credential: Literal["deleted", "kept", "pending", "none"] = Field(
        default="none",
        description=(
            "`deleted`: the worker deleted the stored token; `kept`: the credential is one"
            " an operator wrote, which stays with them; `pending`: the worker has not"
            " confirmed every account, so call again; `none`: no account was found."
        ),
    )
    copies: Literal["kept", "none"] = Field(
        default="none",
        description=(
            "`kept`: an active source reads through one of the accounts, and its stored"
            " copies are kept until the source is retired; `none` otherwise."
        ),
    )


class WorkerResourcesInput(PerItemInput, AudienceInput):
    """List or search the resources of the caller's own worker account; nothing is stored."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the account is linked in.")
    worker_id: UUID = Field(description="Worker of the approved profile.")
    profile_digest: _ProfileDigest = Field(description="Digest of the approved profile.")
    connection_id: UUID = Field(
        description="Opaque ID of the caller's own worker account, as the accounts list names it."
    )
    query: Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=MAX_LISTING_QUERY_CHARS),
        AfterValidator(listing_query),
    ] = Field(
        default="",
        description="What to search the account for, at most 1000 characters with no control"
        " character; empty, the default, lists the account's resources instead.",
    )
    cursor: Annotated[str, AfterValidator(listing_cursor)] | None = Field(
        default=None,
        description="The previous answer's `next_cursor`, sent with the same query; omit for"
        " the first page.",
    )


class WorkerResourceChoice(BaseModel):
    id: str = Field(description="The exact id a worker source's selection names.")
    title: str = Field(description="The server's title for the resource.")


class WorkerResourcesOutput(AudienceEcho):
    status: Literal[
        "ok", "denied", "reconnect", "unsupported", "overloaded", "timeout", "unavailable"
    ] = Field(
        description=(
            "`ok` carries the page; `denied`: the caller cannot register a source here, or"
            " the connection is not the caller's own active account on that profile;"
            " `reconnect`: the account must be connected again; `unsupported`: the server"
            " does not list resources (no query) or the profile maps no search tool (a"
            " query), or its page cannot be shown; `overloaded` and `timeout` may be"
            " retried; `unavailable`: the deployment, the approval or the worker cannot"
            " serve it now." + NO_DECLARATION
        )
    )
    items: list[WorkerResourceChoice] = Field(
        default_factory=list, description="The page's resources; empty unless `status` is `ok`."
    )
    next_cursor: str | None = Field(
        default=None,
        description="Send it as `cursor` for the next page; none on the last page the"
        " server offers.",
    )
    complete: bool = Field(
        default=False,
        description="Whether this page is the last the server offers and holds every row of"
        " it. It describes this page only: the pages read together may still not be"
        " everything the account holds.",
    )


class WorkerCapabilitiesInput(ReplyResume):
    """Read what the server behind the caller's own worker account supports; nothing is stored."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the account is linked in.")
    worker_id: UUID = Field(description="Worker of the approved profile.")
    profile_digest: _ProfileDigest = Field(description="Digest of the approved profile.")
    connection_id: UUID = Field(
        description="Opaque ID of the caller's own worker account, as the accounts list names it."
    )


# What a server offers Loom on one point; `unknown` is a point no server can settle.
_Support = Literal["supported", "unsupported", "unknown"]


# The eight `_Support` fields are `source_contract.WORKER_WORDS`, in that order; a unit
# test holds the two together.
class WorkerCapabilitiesOutput(BaseModel):
    status: Literal[
        "ok", "denied", "reconnect", "unsupported", "overloaded", "timeout", "unavailable"
    ] = Field(
        description=(
            "`ok` carries the eight words, each none otherwise; `denied`: the caller is not"
            " a member of the collection in a session that declared protection, or the"
            " connection is not the caller's own active account on that profile;"
            " `reconnect`: the account must be connected again; `unsupported`: the server's"
            " replies could not be read within the worker's limits, or its mapped read tool"
            " is missing or changed; `overloaded` and `timeout` may be retried;"
            " `unavailable`: the deployment, the approval or the worker cannot serve it"
            " now." + NO_DECLARATION
        )
    )
    listing: _Support | None = Field(
        default=None,
        description="`supported` when the server advertises resources and the profile reads"
        " them by the protocol's own call, which is when `knowledge.source.worker_resources`"
        " lists; `unsupported` otherwise.",
    )
    search: _Support | None = Field(
        default=None,
        description="`supported` when the profile maps a search tool and the server lists"
        " that tool with the schemas the profile was approved with; `unsupported` otherwise.",
    )
    revisions: _Support | None = Field(
        default=None,
        description="`supported` when the profile's read mapping names a revision field;"
        " `unsupported` otherwise, and Loom then tells a change by comparing content hashes.",
    )
    removal_evidence: _Support | None = Field(
        default=None,
        description="Always `unsupported`: the protocol gives no proof that a resource is"
        " gone, so a stored copy is retired only when the server itself denies the read.",
    )
    subscriptions: _Support | None = Field(
        default=None,
        description="`supported` when the server advertises resource subscriptions and the"
        " profile reads resources by the protocol's own call; `unsupported` otherwise.",
    )
    list_changes: _Support | None = Field(
        default=None,
        description="`supported` when the server advertises that it announces a changed"
        " resource list and the profile reads resources by the protocol's own call;"
        " `unsupported` otherwise.",
    )
    complete_enumeration: _Support | None = Field(
        default=None,
        description="`unknown` when `listing` is `supported`, since nothing in a listing"
        " promises to be everything; `unsupported` when it is not; never `supported`.",
    )
    document_permissions: _Support | None = Field(
        default=None,
        description="Always `unsupported`: Loom cannot read who may see a document on the"
        " server, which is why a copy stays with its owner.",
    )


class WorkerSourceSetup(BaseModel):
    """A worker source to set up on the caller's own linked worker account."""

    model_config = ConfigDict(hide_input_in_errors=True)

    org: _ScopeName = Field(description="Organization that owns the collection.")
    namespace: _ScopeName = Field(description="Collection the source is registered in.")
    name: _SourceName = Field(
        description="Source name: 2-32 lower-case letters, digits, - or _, starting with a letter."
    )
    worker_id: UUID = Field(description="Worker of the approved profile.")
    profile_digest: _ProfileDigest = Field(description="Digest of the approved profile.")
    connection_id: UUID = Field(
        description="Opaque ID of the caller's worker account linked in this collection."
    )
    # `WorkerMode`'s values spelled out, so the reference and the generated SDKs list them.
    mode: Literal["live", "snapshot", "selected_refresh"] = Field(
        description="`live` keeps no copy; `snapshot` and `selected_refresh` keep one for the"
        " owner, and answer `unavailable` while the deployment keeps no worker copies."
    )
    interval_seconds: Annotated[int, Field(ge=300, le=86_400, strict=True)] | None = Field(
        default=None,
        description="Required for `selected_refresh` and refused for the other modes: the least"
        " seconds between a resource's copies, 300 to 86400.",
    )
    team_access: bool = Field(
        default=False,
        description="Let other members read a `live` source through their own linked"
        " accounts; `unavailable` for another mode or while the deployment serves no team"
        " reads.",
    )
    selection: list[ResourceIdentity] = Field(
        min_length=1,
        max_length=MAX_SETUP_RESOURCES,
        description="The exact resources the source reads, in order: 1 to 240 distinct ids.",
    )
    replaces: UUID | None = Field(
        default=None,
        description="The ID of the caller's own source of this name whose selection this"
        " replaces (`worker.source_id` on its list entry); every other field must be the"
        " source's own, and the source keeps its ID and the copies of the resources that"
        " stay.",
    )

    @model_validator(mode="after")
    def _check_selection(self) -> Self:
        # Raises WorkerSetupRejected, a ValueError, which the model answers as invalid input.
        checked_worker_selection(tuple(self.selection), self.mode)
        if (self.interval_seconds is None) == (self.mode == "selected_refresh"):
            raise ValueError(
                "interval_seconds is required for selected_refresh and refused for the other modes"
            )
        return self


class WorkerPreviewInput(WorkerSourceSetup):
    """Preview a worker source on the caller's linked account; nothing is written."""


WorkerPreviewStatus = Literal["ok", "denied", "name_taken", "overloaded", "timeout", "unavailable"]
WorkerRegisterStatus = Literal["ok", "denied", "name_taken", "stale", "overloaded", "unavailable"]


class WorkerPreviewOutput(BaseModel):
    status: WorkerPreviewStatus = Field(
        description=(
            "`ok` carries the preview; `denied`: the caller cannot register it here, the"
            " account cannot read every resource, or `replaces` names no source of the"
            " caller's with these fields; `name_taken`: a source holds the name;"
            " `overloaded` (another selection check on the worker runs in this process, or the"
            " worker is at capacity) and `timeout` may be retried; `unavailable`: the"
            " deployment, approval, mode or team access cannot serve it now." + NO_DECLARATION
        )
    )
    reader_policy: ReaderPolicy | None = Field(
        default=None,
        description="Who reads through the source: `owner_only`, the caller alone;"
        " `current_team_access`, also each member who links their own account.",
    )
    stores_copy: bool | None = Field(default=None, description="Whether Loom stores a copy.")
    disclosure: str | None = Field(default=None, description="What the mode reads and keeps.")
    selected: int | None = Field(default=None, description="Resources the selection names.")
    fingerprint: str | None = Field(
        default=None, description="What the registration will be; send it to register."
    )
    evidence: str | None = Field(
        default=None, description="Opaque proof of the selection check; send it to register."
    )
    expires_at: int | None = Field(
        default=None, description="Unix seconds when the evidence expires; register before."
    )
    adds: int | None = Field(
        default=None, description="With `replaces`: resources the new selection adds."
    )
    removes: int | None = Field(
        default=None, description="With `replaces`: resources the new selection drops."
    )
    keeps: int | None = Field(
        default=None, description="With `replaces`: resources both selections hold."
    )
    team_links_end: bool | None = Field(
        default=None,
        description="With `replaces`: whether each member who linked the source must link"
        " it again, which a team source's replacement asks.",
    )
    retiring: int | None = Field(
        default=None,
        description="With `replaces`: stored copies the new selection does not hold, which"
        " the source's next turn removes.",
    )


class WorkerRegisterInput(WorkerSourceSetup):
    """Register the worker source a preview showed, with its fingerprint and evidence."""

    fingerprint: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] = Field(
        description="The preview's `fingerprint`."
    )
    evidence: Annotated[str, StringConstraints(min_length=1, max_length=4096)] = Field(
        description="The preview's `evidence`."
    )


class WorkerRegisterOutput(BaseModel):
    status: WorkerRegisterStatus = Field(
        description=(
            "`ok` carries the source; `stale`: the preview no longer holds, its evidence"
            " expired or the source changed since, so preview again; `name_taken`: a source"
            " holds the name; `overloaded`:"
            " another change to the collection's sources is running, or a writer holds the"
            " account or approval row, so retry; `denied` and `unavailable` as for the preview."
            + NO_DECLARATION
        )
    )
    source_id: UUID | None = Field(
        default=None, description="The source's ID on `ok`: the held one for a replacement."
    )
    name: str | None = Field(default=None, description="The source's name on `ok`.")
    copies: str | None = Field(
        default=None,
        description="With `replaces`, what the change does to the stored copies: `retiring`"
        " (the next turn removes `retiring` of them), `kept` or `none` (nothing is stored).",
    )
    retiring: int | None = Field(
        default=None,
        description="With `replaces`: stored copies the new selection does not hold.",
    )
