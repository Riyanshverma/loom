"""Repositories: code.repos and the code.repo.* self-service admin ops."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

from server.code.api.models_common import _CodeIdentity
from server.code.api.models_status import CodeTierHealth
from server.code.domain.audience import AUDIENCE_GRANTS_MAX
from server.code.domain.index.remote import RepoReference
from server.code.domain.index.repo_documents import (
    MAX_INDEX_NAMES,
    MAX_PATH_TAG_SEGMENTS,
    MAX_STRIP_PREFIX_CHARS,
    BodyMarks,
)
from server.code.domain.pr_decisions import ReadBackCause
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.erasure.api.erasure import NAMESPACE_LIST_MAX
from server.identity.api.models_grants import WithheldTarget
from server.knowledge.api.models_catalog import CardTag, ItemText, RepoItemKey, SourceCardSummary
from server.knowledge.domain.catalog_card import DESCRIPTION_MAX, ITEM_CARD_ENTRIES_MAX, TAGS_MAX
from server.operations.arguments import PerItemInput
from server.operations.base import CREDENTIAL
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyChars, ReplyResume
from server.settings.catalog import GIT_PROXY_IDENTITY

# An empty `git_proxy_identity` (the deployment's default) or one identity.
_GIT_PROXY_IDENTITY_OR_EMPTY = f"^(?:{GIT_PROXY_IDENTITY.pattern})?$"
# One audience grant as sent: `group:<id>` or `public`, checked by the handler, which
# names the spelling it expects.
AudienceGrant = Annotated[str, StringConstraints(min_length=1, max_length=140)]
# Where a repository's audience grants come from: '' never set, `op` its maintainers,
# `config` the deployment configuration.
AudienceGrantsSource = Literal["", "op", "config"]

# ============================================================
# code.repos — readable repositories and permitted access metadata
# ============================================================


class CodeReposInput(_CodeIdentity, ReplyResume, PerItemInput, AudienceInput):
    """List readable repositories and permitted request-only or adoption metadata.

    Each row names its organization. Rows with readable=False expose namespace
    metadata without populated index counts or watermarks; other inaccessible
    entries are omitted.
    """

    # A caller standing in one checkout (the plugin's code shunt, from the origin
    # remote) names it, and the answer is that repository's entries only — one status
    # read instead of one per configured repository. Matched as owner/name,
    # case-insensitive, with a URL, `.git` or trailing slash tolerated. Empty keeps the
    # full listing.
    repo: RepoReference = Field(default="", max_length=256)
    # The checkout's remotes as ordered candidates (origin, upstream, then the rest;
    # each owner/name or a URL, as `repo`). The first candidate with an indexed entry
    # the caller reads wins; when none has one, a candidate that is a GitHub fork is
    # retried as its parent, then its source. GitHub is asked only about a candidate
    # that names it (a github.com URL or `github.com/owner/name`, not a bare owner/name),
    # and only with LOOM_CODE_FORK_UPSTREAM_LOOKUP_ENABLED on. The answer rows then say
    # how they matched (`matched_via`).
    repos: list[RepoReference] = Field(default_factory=list, max_length=8)
    # The output fields the caller reads (a whitelist resolved against the row model; an
    # unknown name is a 422); unset, every field. `namespace`, `tier_health`, `groups`,
    # `default_branch`, `documents` and `pr_decisions` are always returned. Every list
    # operation is projectable.
    fields: list[str] | None = Field(default=None, fail_fast=True)

    @field_validator("repos")
    @classmethod
    def _repos_bounded(cls, v: list[str]) -> list[str]:
        if any(len(str(r)) > 256 for r in v):
            raise ValueError("each repos entry is at most 256 characters")
        return v


class CodeRepoDocuments(BaseModel):
    """A repository's Markdown files as documents: the option, where the documents are
    and what the last ingest pass left."""

    # Whether the ingest pass keeps one document a selected Markdown file.
    enabled: bool = False
    # The globs, relative to the repository root, that select the files.
    paths: list[str] = Field(default_factory=list)
    # The template of each document's link; '' writes documents with no link.
    link_template: str = ""
    # The namespace the documents are in: the repository's trunk code namespace, or the
    # collection the last pass wrote them into. `knowledge.search` reads them with this
    # namespace in `namespaces`. '' when they are in a collection you cannot read.
    namespace: str = ""
    # The collection the option writes the documents into; '' for the trunk code
    # namespace, and when it is a collection you cannot read.
    collection: str = ""
    # Removed from the start of each path before the link's `{doc_path}` is built.
    link_strip_prefix: str = ""
    # What replaces `.md` or `.markdown` in `{doc_path}`: `keep` (each file's own), ''
    # (none) or `.ext`.
    link_extension: str = "keep"
    # Basenames, without their extension, written as `index` in `{doc_path}`.
    link_index_names: list[str] = Field(default_factory=list)
    # How many directory levels under the strip prefix become `path:` tags; 0 for none.
    path_tag_segments: int = 0
    # `collection_unavailable` when the last pass found the collection deleted, inactive
    # or a person's own, and wrote and retired nothing; '' otherwise.
    unavailable: str = ""
    # Whether a collection the option no longer names may still hold documents the pass
    # wrote there, which the next passes retire. The repository can be removed once its
    # documents are off and this is false.
    leaving: bool = False
    # How many file documents the last pass that brought the tree over left.
    count: int = 0
    # The commit the documents were brought to; '' before the first such pass, and
    # while the option is off.
    head: str = ""
    # Selected files that are not documents because the repository selects more than
    # the deployment's bound on one source's documents, counted from the end of the
    # path order.
    left_out: int = 0
    # Whether names written as code in the documents this repository scopes become
    # anchors (automatic anchors).
    auto_anchors: bool = True
    # The globs of the documents whose names written as code never become anchors, matched
    # against a repository file's path, else the document's address.
    auto_anchor_exclude: list[str] = Field(default_factory=list)
    # How a body-only change of the code marks a section: `demote` ranks it below fresh
    # ones, `label` lists and labels it and sorts it last.
    body_marks: BodyMarks = "demote"
    # The id in the addresses of the repository's documents (`repo-doc:<repo_id>:<path>`).
    repo_id: str = ""
    # Whether code.repo.set_documents admits you on the trunk (admin there by a grant or
    # your token, or a server with auth off).
    can_enable: bool = False
    # While the option is off: what turning it on does and who can, worded for the person
    # (show it as it is); '' while it is on, and with no `repo_id` (it cannot be turned on).
    notice: str = ""
    # What turning the option on does, worded for the person who decides.
    enable_effects: str = ""


class CodeRepoPrDecisionsEffects(BaseModel):
    # What decision offers do for this repository when on, and what off changes, one sentence.
    offers: str = ""
    # What read-back does for this repository when on, with its daily limits, one sentence.
    read_back: str = ""


class CodeRepoPrDecisions(BaseModel):
    """The repository's PR decision switches, served to its maintainers only."""

    # The trunk code namespace that holds the switches.
    namespace: str
    # Whether coding agents are offered decisions blocks and `loom pr decisions` prints one.
    offers: bool = True
    # Whether the descriptions of merged PRs are read for decisions.
    read_back: bool = False
    # When read-back was last turned on, ISO-8601 UTC to the millisecond; the PRs merged
    # since are read. Empty while it is off.
    read_back_since: str = ""
    # Each switch's effect sentence, worded for the repository's forge.
    effects: CodeRepoPrDecisionsEffects = Field(default_factory=CodeRepoPrDecisionsEffects)
    # Why read-back cannot take effect, on or off: every cause that holds, in the order
    # forge_unsupported, pr_history_off, awaiting_first_index, no_model.
    inactive_because: list[ReadBackCause] = Field(default_factory=list)
    # The sentence for each of `inactive_because`, index for index.
    inactive_lines: list[str] = Field(default_factory=list)
    # Live undecided trunk decisions read back from merged PRs; null when the count could
    # not be read.
    undecided: int | None = None
    # When the switches were last set, ISO-8601 UTC to the millisecond; empty before the
    # first set.
    set_at: str = ""


class CodeRepoSummary(ProjectedRow):
    org: str
    namespace: str
    repo: str
    # The repository as one key with its host (`github.com/owner/name`,
    # `git.example.com/team/app`): `repo_key` of the entry's name and remote. `repo` alone
    # does not say the host of an entry the operator named `owner/name`, so a client
    # compares this with a checkout's remote to tell the entry from a namesake on another
    # host. Empty on a row the caller may not read.
    repo_key: str = ""
    branch: str
    # The repository's default branch as its remote names it (the mirror's HEAD); '' when
    # this host keeps no mirror of it, and on a row the caller may not read. The same on
    # every branch row of one repository. The code hook falls back to this branch's index
    # for a checkout branch that has none of its own.
    default_branch: str = ""
    git_head: str = ""
    clone_head: str = ""
    clone_fetched_at: str = ""  # The mirror's last fetch
    fetch_overdue: bool = False  # As code.index_status reports it
    fast_tier_lag: int = -1
    scip_lag: int = -1  # the entry's own compiler tier
    scip_py_lag: int = -1
    scip_producer: str = ""  # which tier scip_lag is: clang | typescript | go | python | jvm
    # Each tier's last recorded outcome, as code.index_status reports it
    tier_health: list[CodeTierHealth] = Field(default_factory=list)
    indexed_at: str = ""  # git_head watermark's updated_at
    last_refresh_at: str = ""
    counts: dict[str, int] = Field(default_factory=dict)
    # Whether the caller may read code; False rows expose permitted request-only or
    # adoption metadata without populated index counts or watermarks.
    readable: bool = True
    # How the namespace is joined and where the caller stands, so the Code view can
    # render Join / Request access / Cancel without a second call. `my_status` is read
    # from the caller's own rows (a delegated token's own too, not its creator's: what a
    # leave or a withdraw ends): `member` when a live grant exists there, `pending` when a
    # request is on file, else `none`.
    join_policy: str = "approval"
    # The access class for this row: "restricted" where its entry (a registry
    # access row winning over the configuration), the classification snapshot or
    # its directory row says so, else "standard". The Code view's pill reads
    # this, not the viewer's own standing — a maintainer of a restricted
    # repository is a member, and must still see "restricted".
    classification: str = ""
    my_status: str = "none"
    # The caller's role on the entry (`admin` = maintainer): its own grant's, else, for a
    # service account that inherits its creator's grants, the creator's on an entry that
    # is not restricted; a delegated token's, its creator's within the token's own claim,
    # as its gate admits it (`authz.delegated_role`). So the card knows who may add a
    # branch; where the entry came from (`config` = the operator's JSON, `registry` =
    # added from the page); and a registry entry's first-index progress: queued →
    # cloning → indexing → embedding → ready | error, with a JSON detail
    # ({done, total, files_per_s, eta} while indexing, {chunks, embedded,
    # embedding_coverage} while embedding, {reason} on error) the card renders. Empty
    # for an entry the operator indexed. `embedding` is the index built but the vector
    # leg still filling; `ready` is only written at LOOM_CODE_READY_EMBED_COVERAGE.
    my_role: str = ""
    # The repository groups holding this namespace (code.repo_group.list), in name order;
    # [] on a row the caller may not read.
    groups: list[str] = Field(default_factory=list)
    source: str = "config"
    stage: str = ""
    stage_detail: str = ""
    # Who builds the index: `local` (this deployment) or `external` (another Loom instance
    # ships it; this deployment keeps no mirror of the repository).
    indexer: str = "local"
    # The same coverage triple as code.index_status.
    chunks_total: int = 0
    chunks_embedded: int = 0
    embedding_coverage: float = 1.0
    # embedding_coverage >= LOOM_CODE_READY_EMBED_COVERAGE: the vector leg answers
    # code.search. The server's verdict, so a client never copies the threshold.
    searchable: bool = True
    # Whether ANY active admin grant exists on the entry — the only signal that says
    # "ownerless, adopt it". `readable=False` does not mean that: a restricted entry is
    # unreadable to its own maintainer through a token that does not name it and is no
    # sign-in of theirs.
    # Fail-open to True when the grants read fails (never offer adopt on a guess).
    has_maintainer: bool = True
    # Why an unreadable row was refused, only as much as the join/request buttons
    # already reveal: `token_scope` (restricted; the caller holds a live grant but this
    # token, no sign-in of theirs, does not name the namespace — use a sign-in or a token
    # that names it),
    # `not_member` (no grant; join or request), `closed` (otherwise). Empty on a
    # readable row, and where a grant read of the listing failed.
    unreadable_reason: str = ""
    # Whether this branch takes its trunk's readers: its stored or configured value; null
    # on a trunk, on a branch not decided yet, on an operator entry that sets no value, and
    # on a row the caller may not read.
    inherits_trunk_access: bool | None = None
    # `inherits`: whoever reads the trunk reads this branch; `from_upgrade`: it will once
    # every live process runs migration 339; `off`: it keeps its own readers, for the reason
    # `inheritance_blocked_by` gives; '' on a trunk, on a branch of a repository with no
    # trunk entry, and on a row the caller may not read.
    inheritance: Literal["", "inherits", "from_upgrade", "off"] = ""
    # Why a branch with `inheritance` `off` keeps its own readers: `field` (its value is
    # false: set so, or, for a restricted operator entry that sets none, the rule's),
    # `undecided` (waits for the code-repos refresher to decide it), `classification`
    # (classified otherwise than its trunk), `join_policy` (a stricter join rule than its
    # trunk's), `unknown` (a classification or join rule could not be read),
    # `several_trunks` (more than one entry could be the repository's trunk, so it has
    # none), `newer_trunk` (the trunk was added from the page after this branch, so it
    # never takes its readers).
    inheritance_blocked_by: Literal[
        "",
        "field",
        "undecided",
        "classification",
        "join_policy",
        "unknown",
        "several_trunks",
        "newer_trunk",
    ] = ""
    # Whether the caller may turn on this restricted branch's trunk readers: an org admin
    # with an admin grant of their own on the branch, where only its value keeps it off.
    # False on every other row: a standard repository's branch admin turns it on from
    # `my_role`.
    may_turn_on_inheritance: bool = False
    # The groups (`group:<id>`), or `public`, that read the repository under an audience
    # besides every org audience of org-readable code: its trunk's on a branch that takes
    # the trunk's readers; [] when none, and on a row the caller may not read.
    audience_grants: list[str] = Field(default_factory=list)
    # Who set them: `op` its maintainers, `config` the deployment configuration, '' never
    # set (and on a row the caller may not read).
    audience_grants_source: AudienceGrantsSource = ""
    # The namespace of the repository's trunk, whose access change also reaches every
    # branch that takes its readers: the row's own on the trunk, '' where the repository
    # has none, on a branch registered before its trunk, on another entry on `master` or
    # `main`, and on a row the caller may not read.
    trunk_namespace: str = ""
    # The namespace the repository's documents live in (its trunk branch's); the same on
    # every branch row of the repository.
    docs_namespace: str = ""
    # The repository's primary code namespace — its trunk branch's, the same on every
    # branch row (`code-clickhouse` for code-clickhouse-26-x). The repository's shared
    # file rules live there, under the repository's own access; the plugin's
    # file-context hook reads it beside the caller's namespace. Equal to
    # `docs_namespace` by construction (the documents live in the same place).
    primary_namespace: str = ""
    # The trackers this code namespace links, primary first ([] = none), on a row the
    # caller maintains; None (absent) otherwise — a restricted tracker's name is not
    # said to a reader.
    bound_trackers: list[str] | None = None
    # The repository's Markdown files as documents (`code.repo.set_documents`), the same
    # on every branch row; None (absent) on a row the caller may not read, and on a
    # branch row whose trunk the caller may not read.
    documents: CodeRepoDocuments | None = None
    # The repository's PR decision switches (`code.repo.set_pr_decisions`), the same on
    # every row of the repository; only for a caller that operation admits on the trunk.
    pr_decisions: CodeRepoPrDecisions | None = None
    # Set only when the call named `repos` candidates. `candidate` = the row's
    # repository is one of them; `fork_of` = a candidate is a GitHub fork of the row's
    # repository. `checkout_slug` is the candidate (lower-case owner/name) that led to
    # the row.
    matched_via: str | None = None
    checkout_slug: str | None = None


class CodeReposOutput(AudienceEcho):
    # Readable entries and permitted request-only or adoption metadata, narrowed to
    # the `repo` / `repos` match when either was given; [] when none.
    repos: list[CodeRepoSummary]
    # Whether this deployment adds and retires repositories from the page
    # (LOOM_CODE_SELF_SERVICE_ENABLED). Off: `code.repo.add` refuses with SELF_SERVICE_OFF,
    # and `code.repo.remove` refuses an operator entry with REPO_FROM_CONFIG.
    self_service: bool = True


# What `code.repo.add` and `code.repo.remote_branches` take as `repo`.
_REPO_TO_ADD = (
    "GitHub owner/name or an HTTPS/SSH Git URL; on a single-user server also an absolute "
    "path, or its file:// URL, under a directory LOOM_CODE_LOCAL_ROOTS lists."
)


class CodeRepoAddInput(BaseModel):
    """Add a repository's branch as a new read-only index. Any signed-in person of the
    org may; they become its first maintainer. The remote must answer `git ls-remote`
    for the branch with the token given (or none, for a public repository) before
    anything is written. With `indexer: external` another Loom instance builds the index
    and ships it here: no remote is read, and the entry takes the namespace and indexing
    fields of the indexer's own entry, so its shipments fit it."""

    org: str
    repo: str = Field(..., description=_REPO_TO_ADD)
    # Blank asks the remote for its symbolic default branch.
    branch: str = ""
    name: str = Field(
        "",
        # `code-`, the stem, `-` and one branch character fill a namespace's 63 characters.
        pattern=r"^([a-z0-9]+(-[a-z0-9]+)*)?$",
        max_length=56,
        description=(
            "The stem of the index's namespace: `code-<name>` for a `main` or `master` branch, "
            "`code-<name>-<branch>` for any other, in place of the last segment of the "
            "repository's path. Lowercase letters, digits and single hyphens between them, "
            "at most 56 characters. Default '': the repository's own name."
        ),
    )
    # `open`: any org member joins at once; `approval`: a maintainer approves each
    # request. A `restricted` repository is registered as `approval`, or `closed` when
    # its name is taken back from a closed restricted one, and so is a repository added
    # by path, whatever is sent.
    join_policy: Literal["open", "approval"] = "open"
    # `standard` or `restricted` (a reader needs an approved grant, and a token that names
    # the namespace or the reader's own sign-in). A name taken back from a soft-deleted
    # restricted row stays `restricted`.
    classification: Literal["standard", "restricted"] = "standard"
    access_token: str = Field(
        "",
        description="Token for a private HTTPS remote; stored encrypted, never returned.",
        json_schema_extra=CREDENTIAL,
    )
    git_proxy_identity: str = Field(
        "",
        pattern=_GIT_PROXY_IDENTITY_OR_EMPTY,
        description=(
            "The user name this repository's git presents to the deployment's git proxy; "
            "only a platform admin may set it. Default '': the deployment's default identity."
        ),
    )
    # Path prefixes to index (`src/`, `lib/`); blank entries are dropped, [] indexes the
    # whole tree.
    path_prefixes: list[str] = Field(default_factory=list, fail_fast=True)
    # Globs never indexed for this repository (`vendor/`, `*.generated.go`); [] keeps the
    # deployment's default exclude list.
    exclude: list[str] = Field(default_factory=list, fail_fast=True)
    # Refuse generated content (Go's `// Code generated … DO NOT EDIT.` header, the
    # `@generated` marker, the repository's `.gitattributes` linguist rules) — on unless
    # the maintainer says otherwise
    exclude_generated: bool = True
    # The compiler tier's producer; "" infers it from the tree's manifests (go.mod → go,
    # tsconfig / package.json → typescript, a root CMakeLists.txt → clang, pyproject →
    # python, a root pom.xml, Gradle build or settings file, or build.sbt → jvm)
    scip_producer: Literal["", "go", "typescript", "clang", "python", "jvm"] = ""
    # Globs indexed but never described or embedded (`tests/**`); blank entries are dropped.
    embed_exclude: list[str] = Field(default_factory=list, fail_fast=True)
    # Index `contrib/` paths, which the built-in rules leave out.
    include_contrib: bool = False
    # `contrib/` prefixes indexed while `include_contrib` is off (`contrib/weave`).
    include_contrib_paths: list[str] = Field(default_factory=list, fail_fast=True)
    # The repository's own ignore file, whose patterns are never indexed; '' honours none.
    # Unset: `.loomignore`.
    ignore_file: str | None = None
    # More branches chosen at add time, each its own index sharing the mirror and
    # inheriting rule, token, git proxy identity, paths and indexing fields; per-branch
    # refusals come back in `skipped`, never undoing the ones registered.
    branches: list[str] = Field(default_factory=list, max_length=12)
    # Who builds the index: `local` (this deployment clones and indexes the repository)
    # or `external` (another Loom instance indexes it and ships the index here with
    # code.paths_ingest). An external add needs an explicit `branch`, reads no remote and
    # takes no `access_token`, `git_proxy_identity` or `branches`.
    indexer: Literal["local", "external"] = "local"
    # With `indexer: external`, the namespace of the indexer's own entry, which a shipment
    # must match; blank gives the namespace a local add would get. A local add names none.
    index_namespace: str = ""


class CodeRepoRemoteBranchesInput(ReplyChars):
    """What a Git remote shows before anything is written — every branch with
    its head, the default branch, the ones that look like release branches, and the ones
    indexed here already — so the add dialog offers a choice instead of one text field.
    The token, if any, is used for this one read and not stored."""

    org: str = Field(..., description="The org adding the repository.")
    repo: str = Field(..., description=_REPO_TO_ADD)
    access_token: str = Field(
        "", description="Token for a private HTTPS remote; used once.", json_schema_extra=CREDENTIAL
    )
    git_proxy_identity: str = Field(
        "",
        pattern=_GIT_PROXY_IDENTITY_OR_EMPTY,
        description=(
            "The user name this read presents to the deployment's git proxy; only a "
            "platform admin may set it. Default '': the deployment's default identity."
        ),
    )
    # a repository can have thousands of heads (ClickHouse has ~16,000)
    query: str = Field(
        "", max_length=200, description="Case-insensitive substring of the branch name to match."
    )
    limit: int = Field(
        60, ge=1, le=500, description="How many matching branches to return (default 60)."
    )


class CodeRepoRemoteBranchesOutput(BaseModel):
    org: str
    # Stable repository identity: owner/name on GitHub, host/owner/name on another host,
    # `local/<10 hex>/<name>` for a repository added by path.
    repo: str
    remote: str = ""
    provider: str = "git"
    warnings: list[str] = Field(default_factory=list)
    # The branch the remote reports as its default.
    default_branch: str = ""
    # [{name, sha}] — default first, then release-shaped, then the rest
    branches: list[dict[str, str]] = Field(default_factory=list)
    # release-shaped branches not indexed yet (26.8, release/1.2, stable-x)
    suggested: list[str] = Field(default_factory=list)
    # [{branch, namespace}] already indexed in this org
    indexed: list[dict[str, str]] = Field(default_factory=list)
    # how many more indexes the org may add (code_self_service_max_repos − active)
    cap: int = 0
    # `branches` is the first `limit` matches of `query` over `total`
    # heads (the default and the indexed ones always included); `truncated`
    # says a search is needed to see the rest
    total: int = 0
    # How many heads match `query` (all of them when it is empty).
    matched: int = 0
    # True when some matching heads are not in `branches`.
    truncated: bool = False
    # The filter as applied: trimmed and lower-cased; '' = no filter.
    query: str = ""


class CodeRepoAddBranchInput(BaseModel):
    """Index another branch of a repository the caller maintains. `namespace` is any
    existing index of that repository (the transport's ADMIN gate on it is who may
    call); the new index inherits the remote, token, prefixes, classification and join
    rule. It inherits the index's git proxy identity too, and where there is one only
    a platform admin may add the branch."""

    org: str
    namespace: str
    # The branch to index as a new namespace; it must exist on the remote.
    branch: str
    # Whether the new branch takes its trunk's readers (it must also be classified as the
    # trunk is, with a join rule no stricter); false closes the new branch to the trunk's
    # readers from creation. True stores the branch undecided, decided by the rule against
    # the trunk, on a repository with no trunk yet, from another entry on `master` or
    # `main` than the trunk, which is no branch of it, from a branch registered before its
    # trunk (`newer_trunk`), whose readers that branch never takes, from a branch whose
    # own value is not true, and where the new branch is registered classified otherwise
    # than its trunk or under a stricter join rule.
    inherits_trunk_access: bool = True


class CodeRepoRemoveInput(BaseModel):
    """Retire a repository index. `confirm` must equal the namespace. The registry row and
    the directory row go inactive at once; what Loom stores in the namespace (its code_*
    rows and any memories and documents) is erased by a background saga, and copies an
    external trace backend holds stay until `erasure.request` with scope `namespace`; the
    bare mirror Loom made is deleted when no other branch of the repository uses it. An
    operator entry whose namespace is not a code namespace is refused
    (REPO_NAMESPACE_SHARED). An operator-configured entry is retired the same way and stays
    retired on every replica while the configuration still lists it, until the repository is
    added again; with self-service off it is refused (REPO_FROM_CONFIG). An index whose
    Markdown documents are in a collection, or still leave one, is refused
    (DOCUMENTS_PLACED, 409): turn them off with `code.repo.set_documents`, then remove it
    once `code.repos` shows `documents.leaving` false. The documents' card a collection
    still holds comes back to the namespace first, and is erased with it."""

    org: str
    namespace: str
    # Must equal `namespace`, or the call is refused with CONFIRM_REQUIRED.
    confirm: str = ""


class CodeRepoSetAccessInput(BaseModel):
    """A maintainer sets a repository's access — its classification (`standard` |
    `restricted`) and join policy (`open` | `approval` | `closed`) — or whether a branch
    takes its trunk's readers. A call on the trunk applies its access to every branch that
    takes the trunk's readers. Widening a restricted index to standard needs `confirm`
    equal to the namespace. This op never sets a restricted index `open`."""

    org: str
    namespace: str
    # `standard` or `restricted` (case-insensitive); anything else is BAD_CLASSIFICATION.
    # Null keeps the current classification.
    classification: str | None = None
    # `open`, `approval` or `closed` (case-insensitive); `open` with `restricted` is refused.
    # Null keeps the current join policy.
    join_policy: str | None = None
    # Must equal `namespace` when the call widens `restricted` to `standard`, which also
    # needs an admin grant of the caller's own there (a copy that does not come from one
    # of the repository's operator entries does not count); else unused.
    confirm: str = ""
    # A branch only, in a call of its own: false stops it taking its trunk's readers; true
    # starts it again where it is classified as its trunk is, with a join policy no
    # stricter. On a restricted repository true is an org admin's with an admin grant of
    # their own on the branch, sent first as a dry run, then with its `preview_sha256`.
    inherits_trunk_access: bool | None = None
    # The groups (`group:<id>`), or `public`, that read the repository under an audience,
    # in a call of its own: null keeps the stored list, [] clears it. Set on the trunk, or
    # on a branch that keeps its own readers; adding `public` is an org admin's, sent first
    # as a dry run, then with its `preview_sha256`.
    audience_grants: list[AudienceGrant] | None = Field(
        default=None, max_length=AUDIENCE_GRANTS_MAX
    )
    # With `inherits_trunk_access` true on a restricted repository, or with
    # `audience_grants`: answer the preview and change nothing.
    dry_run: bool = False
    # The `preview_sha256` of the dry run this call confirms.
    preview_sha256: str = Field("", pattern=r"^([0-9a-f]{64})?$")


class InheritancePreview(BaseModel):
    """Who would read a restricted branch once it takes its trunk's readers."""

    trunk: str
    # People and accounts with a live direct grant on the trunk and none on the branch.
    direct_grant_holders: int
    # Send this back as `preview_sha256` to confirm; it changes when a grant on the trunk
    # does.
    preview_sha256: str


class RepoAudienceCounts(BaseModel):
    """What a repository's audience grants reach: its namespaces, code and shared rows."""

    # The repository's namespace and the branches that take its readers which `code.repos`
    # lists to the caller; the counts cover every branch that takes them.
    namespaces: list[str] = Field(default_factory=list)
    # The indexed code chunks of those namespaces.
    chunks: int = Field(default=0, ge=0)
    # The indexed files of those namespaces.
    files: int = Field(default=0, ge=0)
    # Shared memory rows, active records and current documents written for no one user.
    rows: int = Field(default=0, ge=0)


class RepoAudiencePreview(RepoAudienceCounts):
    """An audience grants change's dry run: its counts, the rows it withholds, its hash."""

    # Send this back as `preview_sha256` to confirm; it changes when the change, the
    # grants on the repository or its stored audience grants do, never with the counts.
    preview_sha256: str
    # A change that adds or drops `public`: each place the caller reads whose rows would
    # be withheld from readers who cannot read a namespace they were written from, with
    # their estimated count; empty for any other change.
    withheld: list[WithheldTarget] = Field(default_factory=list)
    # True when `withheld` was cut at its first 200 places.
    withheld_truncated: bool = False


class CodeRepoSetAccessOutput(BaseModel):
    org: str
    namespace: str
    # The repository's GitHub owner/name.
    repo: str
    # The entry's classification after this call (lower-cased): as written by an access
    # change, and as it stands by its two rows (with neither row, as configured) for a
    # call that changes no access.
    classification: str
    # The entry's join policy after this call (lower-cased): as written by an access
    # change, and the directory row's (with no directory row, the registry row's; with
    # neither row, as configured) for a call that changes no access.
    join_policy: str
    # The entry's classification before this call: `restricted` when its directory row or
    # its registry row said so (an operator entry with no registry row: as configured).
    previous_classification: str
    # The join policy before this call: the directory row's, and with no directory row the
    # registry row's, which can be `closed` (where none is stored: `open` for a public
    # entry, else `approval`).
    previous_join_policy: str
    # True when the namespace's directory row got the new access too, a branch added
    # from the page with no row yet getting its first one; False for an operator entry
    # with no directory row.
    directory_updated: bool
    # every process re-reads the access row within this many seconds
    effective_within_s: int
    # Whether the namespace takes its trunk's readers, as stored or configured after this
    # call; null for an undecided value.
    inherits_trunk_access: bool | None = None
    # This call's access change set the branch apart from its trunk (classified otherwise,
    # or a stricter join policy), so it no longer takes the trunk's readers.
    inheritance_turned_off: bool = False
    # A call on a trunk: the branches it wrote, of those `code.repos` lists to the caller:
    # those that take its readers, with the same access, and those a restriction
    # restricted under their own stricter join policy.
    applied_to: list[str] = Field(default_factory=list)
    # A call on a trunk: its other branches that `code.repos` lists to the caller, which
    # keep their own readers and access.
    left_unchanged: list[str] = Field(default_factory=list)
    # A dry run's answer, and a confirm's counts as it applied: who reads the branch then.
    preview: InheritancePreview | None = None
    # A call that sends `audience_grants`: the repository's list after it, as it stays
    # after a dry run. [] on any other call, which changes the list only when a
    # restriction drops `public`; `code.repos` lists it.
    audience_grants: list[str] = Field(default_factory=list)
    # A call that sends `audience_grants`: the repository's list before it; [] on any
    # other call.
    previous_audience_grants: list[str] = Field(default_factory=list)
    # A call that sends `audience_grants`: who set the list after it (`code.repos`'s
    # `audience_grants_source`); '' on any other call.
    audience_grants_source: AudienceGrantsSource = ""
    # An audience grants dry run's answer; nothing was stored.
    audience_preview: RepoAudiencePreview | None = None
    # A confirmed `public` addition's counts, read again as it applied.
    audience_applied: RepoAudienceCounts | None = None


class CodeRepoSetSourceInput(BaseModel):
    """A maintainer sets the trackers this repository reads (the registered records of its
    issues, PRs, tests and incidents), in order. The FIRST is
    the primary — its numbers are the repository's issue and PR numbers, so every lookup
    by number reads it; every linked tracker is searched. `[]` unlinks all."""

    org: str
    namespace: str
    # Tracker namespaces of this org, primary first (duplicates dropped; [] unlinks all); a new
    # link needs the tracker's admin.
    tracker_namespaces: list[str] = Field(max_length=8)


class CodeRepoSetSourceOutput(BaseModel):
    org: str
    namespace: str
    # the links as written (primary first)
    tracker_namespaces: list[str] = Field(default_factory=list)
    # The links before this call, primary first ([] = none).
    previous_tracker_namespaces: list[str] = Field(default_factory=list)
    # Seconds within which every process re-reads the links.
    effective_within_s: int
    # Linked trackers that do not list this repository (they read only the repositories
    # they name, so they answer nothing here), and the sentence that says so
    not_covering: list[str] = Field(default_factory=list)
    # One clause per `not_covering` tracker naming the repositories it reads, and one naming
    # the registered branches that read these links too; '' when neither.
    warning: str = ""


class CodeRepoSetDocumentsInput(PerItemInput, AudienceInput):
    """A maintainer turns a repository's Markdown files into documents, or off again.
    `namespace` is the repository's trunk code namespace, where the documents are
    written unless `collection` names a collection; `code.repos` names where they are in
    `documents.namespace`. The ingest pass then keeps one document a selected file, with
    the date of the commit that last changed it and of the one that added it, and
    retires the document of a file that left the tree or the selection. Off retires the
    documents the pass wrote."""

    org: str
    namespace: str
    # True keeps one document for each selected Markdown file; false retires the
    # documents the pass wrote.
    enabled: bool
    # Globs relative to the repository root, at most 20; [] (the default) selects every
    # file whose name ends in `.md`. That default is the glob `**/*.md`: `**/` matches any run
    # of directories, `*` and `?` stay inside one path segment. Only Markdown files (`.md`,
    # `.markdown`) become documents.
    paths: list[str] = Field(default_factory=list, max_length=20)
    # The template of each document's link, an https URL with `{branch}`, `{path}`,
    # `{commit}` (the commit the file was read at) and `{doc_path}` (the path under the
    # link rules below), such as `https://github.com/owner/name/blob/{commit}/{path}` or
    # `https://docs.example.com/{doc_path}`. '' writes no link.
    link_template: str = Field(default="", max_length=2048)
    # A collection of this org (`col-...`) the documents are written into instead of the
    # repository's own code namespace, '' to move them back there; a collection the call
    # moves them to needs admin on it, and the stored one is kept unchecked. None keeps
    # the stored value.
    collection: str | None = Field(default=None, max_length=NAMESPACE_MAX_LEN)
    # Removed from the start of each path before `{doc_path}` is built, such as
    # `docs/src/`. None keeps the stored value.
    link_strip_prefix: str | None = Field(default=None, max_length=MAX_STRIP_PREFIX_CHARS)
    # `keep` (each file's own extension), '' (none) or `.ext`, replacing `.md` or
    # `.markdown` in `{doc_path}`, such as `.html`. None keeps the stored value.
    link_extension: str | None = Field(default=None, max_length=17)
    # Basenames, without their extension, written as `index` in `{doc_path}`, such as
    # `README`; at most 8. None keeps the stored list.
    link_index_names: list[str] | None = Field(default=None, max_length=MAX_INDEX_NAMES)
    # How many directory levels under the strip prefix become `path:` tags, 0 to 8. None
    # keeps the stored value.
    path_tag_segments: int | None = Field(default=None, ge=0, le=MAX_PATH_TAG_SEGMENTS)
    # Whether names written as code in the documents this repository scopes become
    # anchors, in its own documents and in every namespace's; None keeps the stored value.
    auto_anchors: bool | None = None
    # Globs, at most 20, of documents whose names written as code never become anchors,
    # matched against a repository file's path, else the document's address (such as
    # `CHANGELOG*` or `docs/adr/*`); their explicit anchors still hold. None keeps the
    # stored list; [] excludes none.
    auto_anchor_exclude: list[str] | None = Field(default=None, max_length=20)
    # How a body-only change of the code marks a section: `demote` ranks it below fresh
    # ones, `label` lists and labels it and sorts it last. None keeps the stored value.
    body_marks: BodyMarks | None = None
    # The card of the repository's document set: what its documents hold, what their dates
    # mean and where they stop, at most 500 characters; '' clears it and None keeps it. A
    # call that changes the card restates the option as stored: `enabled`, `paths` and
    # `link_template` replace the stored values on every call, and the card's links are
    # checked against this call's `link_template`.
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)
    # The admin's tags of the document set, at most 8, each <prefix>:<value>; [] clears
    # them and None keeps them.
    tags: list[CardTag] | None = Field(default=None, max_length=TAGS_MAX)
    # Item descriptions by item key, `path:<directory>`, each at most 300 characters; ''
    # removes one and None keeps all.
    item_descriptions: dict[RepoItemKey, ItemText] | None = Field(
        default=None, max_length=ITEM_CARD_ENTRIES_MAX, fail_fast=True
    )


class CodeRepoSetDocumentsOutput(AudienceEcho):
    org: str
    namespace: str
    # The option as written.
    enabled: bool
    # The globs as stored.
    paths: list[str] = Field(default_factory=list)
    # The link template as stored; '' for none.
    link_template: str = ""
    # The option before this call; the defaults when it was never set.
    previous_enabled: bool = False
    # The globs before this call; the default when the option was never set.
    previous_paths: list[str] = Field(default_factory=list)
    # The link template before this call; '' when the option was never set.
    previous_link_template: str = ""
    # The automatic-anchor switch as stored, and before this call.
    auto_anchors: bool = True
    previous_auto_anchors: bool = True
    # The exclusion globs as stored, and before this call.
    auto_anchor_exclude: list[str] = Field(default_factory=list)
    previous_auto_anchor_exclude: list[str] = Field(default_factory=list)
    # How a body-only change marks a section, as stored and before this call.
    body_marks: BodyMarks = "demote"
    previous_body_marks: BodyMarks = "demote"
    # The collection the documents are written into, as stored and before this call; ''
    # for the trunk code namespace.
    collection: str = ""
    previous_collection: str = ""
    # The link rules as stored, and before this call.
    link_strip_prefix: str = ""
    previous_link_strip_prefix: str = ""
    link_extension: str = "keep"
    previous_link_extension: str = "keep"
    link_index_names: list[str] = Field(default_factory=list)
    previous_link_index_names: list[str] = Field(default_factory=list)
    # The `path:` facet levels as stored, and before this call.
    path_tag_segments: int = 0
    previous_path_tag_segments: int = 0
    # The document set's card as stored, with this call's lint advice; an older server
    # answers none.
    card: SourceCardSummary | None = None


class CodeRepoSetPrDecisionsInput(BaseModel):
    """A maintainer turns decision offers or read-back on or off for one repository.
    `namespace` is the repository's trunk code namespace; `code.repos` names it in
    `pr_decisions.namespace`. Offers off, `decision.pr_block` answers no block for the
    repository's PRs; read-back on, each PR merged from then on is read for decisions."""

    org: str
    namespace: str
    # True offers decisions blocks for this repository's PRs; false stops; null keeps the
    # stored value.
    offers: bool | None = None
    # True reads the description of each PR merged from now on for decisions; false stops;
    # null keeps the stored value.
    read_back: bool | None = None


class CodeRepoSetPrDecisionsOutput(BaseModel):
    org: str
    namespace: str
    # Whether offers are on, as stored.
    offers: bool
    # Whether offers were on before this call.
    previous_offers: bool
    # Whether read-back is on, as stored.
    read_back: bool
    # Whether read-back was on before this call.
    previous_read_back: bool
    # When read-back was last turned on, ISO-8601 UTC to the millisecond; empty while it
    # is off.
    read_back_since: str = ""
    # Each switch's effect sentence.
    effects: CodeRepoPrDecisionsEffects
    # Why read-back cannot take effect while it is on; empty while it is off.
    inactive_because: list[ReadBackCause] = Field(default_factory=list)
    # The sentence for each of `inactive_because`, index for index.
    inactive_lines: list[str] = Field(default_factory=list)
    # When the switches were last set, ISO-8601 UTC to the millisecond: this call's time
    # when it changed them, else the stored one (empty before the first set).
    set_at: str = ""


class CodeRepoRemoveOutput(BaseModel):
    org: str
    namespace: str
    # The retired index's GitHub owner/name.
    repo: str
    # The branch the retired index followed.
    branch: str
    # True when the registry row went inactive by this call, or an operator entry's
    # retirement was recorded.
    registry_deactivated: bool
    # True when the namespace's directory row was deleted.
    directory_deactivated: bool
    # How many code tables keyed by the namespace the erasure saga purges.
    purged_tables: int
    # The erasure saga that purges them — follow it with erasure.status; erasure_recovery
    # resumes it.
    erasure_id: str = ""
    # True when the bare mirror was deleted because no other branch of the repository uses it.
    mirror_removed: bool = False
    # The document sources registered on the namespace (knowledge.source.add), now inactive
    # with their credentials cleared.
    sources_deactivated: list[str] = Field(default_factory=list)
    # True when a legal hold became active on the namespace during the removal: the
    # namespace stays with its held documents, everything else is erased; release the hold,
    # then delete the namespace with namespace.delete.
    namespace_under_legal_hold: bool = False


class CodeRepoRemoveAllInput(BaseModel):
    """Retire the listed `namespaces`, branches of one repository, in one call. `namespace`
    is any branch's index (the ADMIN gate is checked on it, then on each branch);
    `confirm` must equal the repository's name as `code.repos` lists it. A listed
    namespace that is not a branch of the repository, or that the caller does not
    administer, is reported in `refused` as NOT_A_REPO; an unlisted branch is left
    alone. A branch whose Markdown documents are in a collection, or still leave one, is
    reported in `refused` as DOCUMENTS_PLACED, as `code.repo.remove` refuses it."""

    org: str
    # Any branch of the repository: the ADMIN check runs on it first, and when it is listed
    # it is retired last, so a retry still has its anchor.
    namespace: str
    # Must equal the repository (`owner/name`), or the call is refused with CONFIRM_REQUIRED.
    confirm: str = ""
    # The branch indexes to retire, as the confirmation named them; nothing else is retired.
    # Each listed name is echoed in the answer and the audit row, so both are bounded, and
    # one erasure saga purges them all.
    namespaces: list[Annotated[str, Field(max_length=NAMESPACE_MAX_LEN)]] = Field(
        min_length=1, max_length=NAMESPACE_LIST_MAX
    )


class CodeRepoRemoveRefused(BaseModel):
    # The branch's index that was not retired.
    namespace: str
    # The branch the index followed; '' for a namespace that is no branch of the repository.
    branch: str
    # The error code a single `code.repo.remove` would have answered (REPO_FROM_CONFIG, ...).
    code: str
    # Why, for a person: a refusal's own message, a generic one for an internal error, or
    # "retired, and not erased" for a branch left unlisted with its rows to erase.
    message: str
    # True for a branch retired and not erased: it is no longer listed, so a retry cannot
    # reach it, and its rows wait for `erasure.request`. False: still listed, to retry.
    retired: bool = False


class CodeRepoRemoveAllOutput(BaseModel):
    org: str
    # The retired repository's owner/name.
    repo: str
    # One entry per retired branch, as `code.repo.remove` answers it.
    removed: list[CodeRepoRemoveOutput] = Field(default_factory=list)
    # The listed namespaces that were not retired, or retired and not erased (`retired`),
    # with why.
    refused: list[CodeRepoRemoveRefused] = Field(default_factory=list)


class CodeRepoAddOutput(BaseModel):
    org: str
    namespace: str
    # Stable repository identity: owner/name on GitHub, host/owner/name on another host,
    # `local/<10 hex>/<name>` for a repository added by path.
    repo: str
    remote: str = ""
    provider: str = "git"
    # The branch the new index follows.
    branch: str
    # The join policy as registered (`approval` for a restricted repository and for a
    # path `code.repo.add` registers, `closed` for a branch `code.repo.add_branch` adds to
    # a closed one and for a name taken back from a closed restricted one).
    join_policy: str
    # The classification as registered: `standard` or `restricted`.
    classification: str
    # queued at creation; the worker moves it (see CodeRepoSummary.stage)
    index_stage: str = ""
    # `admin` when the caller became the index's first maintainer (a delegated token: the
    # account that created it did); '' for a caller with no subject.
    my_role: str = "admin"
    # The branch head SHA the remote answered with at add time.
    remote_head: str = ""
    # The other branches registered in the same call ({branch, namespace, remote_head})
    also: list[dict[str, str]] = Field(default_factory=list)
    # The extra branches refused, per branch {branch, reason}; the others stay registered.
    skipped: list[dict[str, str]] = Field(default_factory=list)
