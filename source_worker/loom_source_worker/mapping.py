"""The read mapping: which calls list and fetch a source's documents, written as data.

A mapping pins each tool by the digest of its advertised definition, builds every call
from an argument template, and says how a result is read. Version 2 adds HTTP calls,
follow-up calls, listing levels, pagination styles, JSON paths, dates and authors, error
states, a link pattern, live operations, pacing, the `conformance` block, a field
profile (`fields`) and the upstream API version the mapping was reviewed against
(`api_version`): the keys `V2_DEFAULTS` names. A version 1 mapping is a version 2
mapping without them. `load` checks the complexity budget (`mapping_budget`) before the
model, and admits nothing the format does not name.
"""

from __future__ import annotations

import hashlib
import re
from collections import abc
from collections.abc import Iterator
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, get_args

from jsonschema import Draft202012Validator, SchemaError
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from . import jsonpath, link_pattern, mapping_budget
from ._syntax import canonical, https_origin
from .conformance.spec import Conformance
from .field_profile import ELEMENT, FieldsSpec, Step
from .sync_types import ToolDefinition

PLACEHOLDER = "$value"
# A live operation's parameter, `{"$param": name}`.
PARAM = "$param"
Placeholder = Literal[
    "document_id", "cursor", "since", "scope", "parent", "offset", "page", "page_size", "mailbox"
]
DateFormat = Literal["iso8601", "epoch_s", "epoch_ms"]
MediaType = Literal["text/plain", "text/markdown", "text/html"]

_Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]
_Marker = Annotated[str, StringConstraints(min_length=1, max_length=256)]
_Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Word = Annotated[str, StringConstraints(max_length=256)]
# The keys from a result, or from one listed item, down to a value.
_Path = Annotated[tuple[_Name, ...], Field(min_length=1, max_length=8)]


def _parsed(path: str) -> str:
    jsonpath.parse(path)
    return path


def _pattern(pattern: str) -> str:
    if rule := link_pattern.check(pattern):
        raise ValueError(f"the link pattern breaks the {rule} rule")
    return pattern


# A link template with one `{id}` (`link_pattern`).
_LinkPattern = Annotated[
    str, StringConstraints(max_length=link_pattern.LINK_PATTERN_MAX), AfterValidator(_pattern)
]
# A version 2 path: `$` and its segments (`jsonpath`).
_JsonPath = Annotated[str, StringConstraints(min_length=1, max_length=256), AfterValidator(_parsed)]
# A path into a result: a list of object keys, or a JSON path.
PathSpec = _Path | _JsonPath
# The list of items in a result: empty, or `$`, when the result is itself the list.
_ItemsPath = Annotated[tuple[_Name, ...], Field(max_length=8)] | _JsonPath
_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
# An HTTP header's name.
_Header = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{1,64}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class Limits(_Model):
    # The texts and structured content of one result, in bytes.
    max_result_bytes: int = Field(ge=1, le=16_000_000)
    max_text_bytes: int = Field(ge=1, le=4_000_000)
    max_pages_per_turn: int = Field(ge=1, le=256)


class Matcher(_Model):
    """An answer known by its error flag and the start of its one text block."""

    is_error: bool
    text_prefix: _Marker


class TextFrame(_Model):
    start: _Marker
    end: _Marker


def _marked(template: Any, key: str) -> Iterator[dict[str, Any]]:
    """Each object of a template that holds `key`, at any depth: a placeholder."""
    if isinstance(template, dict):
        if key in template:
            yield template
            return
        template = list(template.values())
    if isinstance(template, list):
        for item in template:
            yield from _marked(item, key)


def _placeholders(template: Any) -> set[str]:
    """The placeholders a template names; a `$value` key in any other form is refused."""
    names: set[str] = set()
    for marked in _marked(template, PLACEHOLDER):
        name = marked[PLACEHOLDER]
        if len(marked) != 1 or name not in get_args(Placeholder):
            raise ValueError("a placeholder is exactly one named value")
        names.add(name)
    return names


class HttpCall(_Model):
    """A request to the upstream's origin, which the worker holds with its credential.
    A path part and a query value are fixed text or a placeholder object; a header is
    fixed text and never a credential."""

    method: Literal["GET", "HEAD", "POST"] = "GET"
    path: tuple[str | dict[str, str], ...] = Field(..., min_length=1, max_length=16)
    query: dict[str, str | dict[str, str]] = Field(default_factory=dict, max_length=32)
    headers: dict[str, str] = Field(default_factory=dict, max_length=16)
    body: dict[str, Any] | None = None
    # The spec marks this POST a read, as a query document is: the budget refuses any
    # other POST, and a GraphQL document that is not a query.
    read_post: bool = False
    graphql: bool = False
    result: Literal["json", "text"] = "json"

    @model_validator(mode="after")
    def _coherent(self) -> HttpCall:
        if any(name.lower() in _CREDENTIAL_HEADERS for name in self.headers):
            raise ValueError("a call names no credential header: the worker adds it")
        if self.body is not None and self.method != "POST":
            raise ValueError("only a POST carries a body")
        for part in (*self.path, *self.query.values()):
            if isinstance(part, dict) and (
                len(part) != 1 or not part.keys() <= {PLACEHOLDER, PARAM}
            ):
                raise ValueError("a placeholder is exactly one named value")
        if any(isinstance(part, str) and (not part or "/" in part) for part in self.path):
            raise ValueError("a fixed path part is one non-empty segment")
        named(self)  # refuses a placeholder the format does not name
        return self


class ToolCall(_Model):
    tool: _Name
    definition_sha256: _Sha256
    arguments: dict[str, Any] = Field(default_factory=dict)


Call = ToolCall | HttpCall


def named(call: Call) -> set[str]:
    """The placeholders a call names."""
    if isinstance(call, ToolCall):
        return _placeholders(call.arguments)
    return _placeholders([*call.path, *call.query.values(), call.body])


class _Bound(_Model):
    """The call of a fetch or a listing: a tool with its pinned definition and its
    argument template, or a version 2 HTTP call."""

    tool: _Name | None = None
    definition_sha256: _Sha256 | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    http: HttpCall | None = None

    def call(self) -> Call:
        """The call as a level, a follow-up and a live operation write it."""
        if self.http is not None:
            return self.http
        assert self.tool is not None and self.definition_sha256 is not None  # checked by load
        return ToolCall(
            tool=self.tool, definition_sha256=self.definition_sha256, arguments=self.arguments
        )

    def _call_placeholders(self) -> set[str]:
        """The placeholders the call names; refuses a call that is not one tool or one
        HTTP request."""
        if (self.tool is None) == (self.http is None):
            raise ValueError("a call names one tool or one HTTP request")
        if self.http is not None:
            if self.definition_sha256 is not None or self.arguments:
                raise ValueError("an HTTP call has no tool definition or arguments")
            return named(self.http)
        if self.definition_sha256 is None:
            raise ValueError("a tool is pinned by its definition_sha256")
        if PLACEHOLDER in self.arguments:
            raise ValueError("the arguments are an object of named values")
        return _placeholders(self.arguments)


class Pagination(_Model):
    """How a listing goes on to its next page. The cursor style reads the listing's
    `next_cursor_path`; `{"$value": "page_size"}` in the call is filled with
    `page_size`."""

    style: Literal["cursor", "offset", "page_number", "link_header", "next_url"]
    page_size: int = Field(100, ge=1, le=1000)
    next_url_path: PathSpec | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Pagination:
        if (self.style == "next_url") != (self.next_url_path is not None):
            raise ValueError("the next_url style reads a next_url_path, and only it does")
        return self


def _paged(
    named: set[str],
    items_path: tuple[str, ...] | str,
    next_cursor_path: PathSpec | None,
    pagination: Pagination | None,
    *,
    tool: bool,
) -> None:
    """Refuse a listing call whose paging does not hold together. A `tool` call's answer
    has no header and names no page a request could ask, so it pages by itself."""
    style = pagination.style if pagination is not None else None
    if tool and style in ("link_header", "next_url"):
        raise ValueError("a listing that calls a tool pages by cursor, offset or page number")
    if ("cursor" in named) != (next_cursor_path is not None):
        raise ValueError("a paged listing has a cursor placeholder and a cursor path")
    if next_cursor_path is not None and items_path in ((), "$"):
        raise ValueError("a result that is itself the list holds no cursor")
    if style not in (None, "cursor") and next_cursor_path is not None:
        raise ValueError("only the cursor style reads a cursor path")
    if style == "cursor" and next_cursor_path is None:
        raise ValueError("the cursor style reads a cursor path")
    if ("offset" in named) != (style == "offset") or ("page" in named) != (style == "page_number"):
        raise ValueError("the offset and page_number styles name their placeholder, and only they")
    if "page_size" in named and pagination is None:
        raise ValueError("a page size placeholder comes with a pagination")


# The placeholders a listing call pages with.
_PAGING = ("cursor", "offset", "page", "page_size")


class Level(_Model):
    """A listing level below the top listing: its call lists the items of one item the
    level above listed, named by the `parent` placeholder."""

    call: ToolCall | HttpCall
    result: Literal["structured", "json_text"] = "structured"
    items_path: _ItemsPath
    id_path: PathSpec
    next_cursor_path: PathSpec | None = None
    pagination: Pagination | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Level:
        names = named(self.call)
        if "parent" not in names or names - {"parent", "scope", *_PAGING}:
            raise ValueError("a level names its parent, and no document or time")
        _paged(
            names,
            self.items_path,
            self.next_cursor_path,
            self.pagination,
            tool=isinstance(self.call, ToolCall),
        )
        return self


class FollowUp(_Model):
    """A call made for each fetched document after its fetch. The document's paths read
    its result as `$.follow_ups.<name>`. An argument may be `{"$value": "document_id"}`
    or `{"$from": {"call": "fetch" | "listing", "path": <JSON path>}}`."""

    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    call: ToolCall | HttpCall
    result: Literal["structured", "json_text", "text"] = "structured"

    @model_validator(mode="after")
    def _coherent(self) -> FollowUp:
        if named(self.call) - {"document_id", "scope"}:
            raise ValueError("a follow-up names the document and the scope only")
        return self


class Tombstone(_Model):
    """An item marked removed: the value at `path` equals one of `equals`."""

    path: PathSpec
    equals: tuple[_Word | int | bool, ...] = Field(..., min_length=1, max_length=8)


class ErrorState(_Model):
    """An upstream answer that ends the turn in a state a person must clear. `action`
    says what an upstream admin does, with `upstream_disabled` only."""

    matcher: Matcher
    state: Literal["needs_reconnect", "rate_limited", "upstream_disabled"]
    action: str = Field("", max_length=200)

    @model_validator(mode="after")
    def _coherent(self) -> ErrorState:
        if self.action and self.state != "upstream_disabled":
            raise ValueError("only upstream_disabled names an action")
        return self


class ApiVersion(_Model):
    """The upstream API version the mapping was reviewed against, in its digest, and
    where the upstream reports the version it serves: an answer header of every HTTP
    request (`header`), a JSON path of the first success of the listing or the fetch in a
    turn (`path` and `binding`), or a protocol server's `serverInfo.version` when its
    session opens (`server_info`). A report of another version ends the turn
    `api_version_changed`. With `request_header`, every HTTP request asks for the
    version in that header."""

    # The alphabet a qualification report writes an API version in, so the version
    # a report names is the mapping's own.
    value: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,64}$")]
    request_header: _Header | None = None
    header: _Header | None = None
    path: _JsonPath | None = None
    binding: Literal["list", "fetch"] | None = None
    server_info: bool = False

    @model_validator(mode="after")
    def _one_report(self) -> ApiVersion:
        if (self.path is None) != (self.binding is None):
            raise ValueError("api_version: a path is read in its binding's answer, and only it")
        if (self.header is not None) + (self.path is not None) + self.server_info != 1:
            raise ValueError("api_version: one of header, path and server_info reports it")
        named = self.request_header
        if named is not None and named.lower() in _CREDENTIAL_HEADERS:
            raise ValueError("api_version: a request header names no credential")
        if self.server_info and named is not None:
            raise ValueError("api_version: a protocol server's session sends no version header")
        return self


class Pacing(_Model):
    """The upstream's own rate, which the turn never exceeds, nor its budget's share."""

    requests_per_second: float = Field(..., gt=0, le=100)
    concurrency: int = Field(1, ge=1, le=8)


_ColumnName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
ColumnType = Literal["string", "integer", "number", "boolean", "datetime", "json"]
CredentialMode = Literal["service", "connected", "obo", "none"]


class LiveColumn(_Model):
    """One column of a live operation's rows: the value at `path` of one result
    element, kept when its JSON type is the column's."""

    name: _ColumnName
    path: PathSpec
    type: ColumnType = "string"

    @model_validator(mode="after")
    def _one_value(self) -> LiveColumn:
        if isinstance(self.path, str) and jsonpath.Star in jsonpath.parse(self.path):
            raise ValueError("a column reads one value")
        return self


class LiveItemRoles(_Model):
    """The columns that make a row an item: its id and title, and the columns that hold
    its link, status, update time and placement, each named once in the operation's
    `columns`."""

    id: _ColumnName
    title: _ColumnName
    url: _ColumnName | None = None
    status: _ColumnName | None = None
    updated_at: _ColumnName | None = None
    placement: _ColumnName | None = None

    def named(self) -> set[str]:
        return {name for name in self.model_dump().values() if name is not None}


def _required_string(parameters: dict[str, Any], name: str) -> bool:
    """Whether the parameter schema requires `name` as a string."""
    prop, required = parameters["properties"].get(name), parameters.get("required")
    return (
        isinstance(prop, dict)
        and prop.get("type") == "string"
        and isinstance(required, list)
        and name in required
    )


class LiveOp(_Model):
    """A named read a live query runs against the upstream. Its call names its
    parameters as `{"$param": name}` alone; `parameters` is their schema (the budget's
    subset), and `golden` the parameters of a run that must answer.

    `kind` says what the call answers: rows (`query`), the one row of an exact `id`
    (`get`), the state of a system (`status`) or items that match a `query` (`search`).
    `credential_mode` is whose credential the call is sent with, and `columns` how
    each result element becomes a row: none is one `value` column holding the
    element's JSON. `max_rows` and `max_result_bytes` bound what one call answers."""

    name: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
    description: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    call: ToolCall | HttpCall
    parameters: dict[str, Any]
    result: Literal["structured", "json_text", "text"] = "structured"
    result_path: PathSpec | None = None
    result_schema: dict[str, Any] | None = None
    golden: dict[str, Any]
    cache_ttl_s: int = Field(0, ge=0, le=3600)
    deadline_s: int = Field(10, ge=1, le=30)
    kind: Literal["query", "get", "status", "search"] = "query"
    credential_mode: CredentialMode = "service"
    columns: tuple[LiveColumn, ...] = Field((), max_length=64)
    item: LiveItemRoles | None = None
    max_rows: int = Field(100, ge=1, le=1000)
    max_result_bytes: int = Field(1_048_576, ge=1024, le=4_000_000)

    @model_validator(mode="after")
    def _coherent(self) -> LiveOp:
        properties = self.parameters.get("properties")
        if named(self.call) or not isinstance(properties, dict):
            raise ValueError("a live operation names the parameters its schema declares")
        # The JSON form, whose lists hold an HTTP call's path parts.
        dumped = self.call.model_dump(mode="json")
        params = {str(marked[PARAM]) for marked in _marked(dumped, PARAM)}
        if not params <= properties.keys():
            raise ValueError("a live operation names the parameters its schema declares")
        if (
            isinstance(self.call, HttpCall)
            and self.call.method == "POST"
            and not self.call.read_post
        ):
            raise ValueError("a live operation's POST is marked a read")
        if self.result == "text" and self.result_path is not None:
            raise ValueError("a text result has no paths")
        columns = {column.name for column in self.columns}
        if len(columns) != len(self.columns):
            raise ValueError("a column is named once")
        if self.item is not None and not self.item.named() <= columns:
            raise ValueError("an item's roles name the operation's columns")
        if self.kind == "get" and not _required_string(self.parameters, "id"):
            raise ValueError("a get operation takes a required string id")
        if self.kind == "search" and (
            not _required_string(self.parameters, "query") or self.item is None
        ):
            raise ValueError("a search operation takes a required string query and maps items")
        try:
            Draft202012Validator.check_schema(self.parameters)
            valid = Draft202012Validator(self.parameters).is_valid(self.golden)
        except SchemaError:
            valid = False
        if not valid:
            raise ValueError("the golden parameters do not meet the parameter schema")
        return self


class Fetch(_Bound):
    result: Literal["structured", "json_text", "text"]
    id_path: PathSpec | None = None
    title_path: PathSpec | None = None
    text_path: PathSpec | None = None
    link_path: PathSpec | None = None
    revision_path: PathSpec | None = None
    # The list of the document's tags in a JSON result.
    tags_path: PathSpec | None = None
    # The document's access list in a JSON result: who may read it upstream, as lists of
    # strings and a boolean for every signed-in reader. A document whose result lacks a
    # value at a named path fails, so none is read without its list.
    access_emails_path: PathSpec | None = None
    access_groups_path: PathSpec | None = None
    access_domains_path: PathSpec | None = None
    access_anyone_path: PathSpec | None = None
    text_frame: TextFrame | None = None
    title_regex: str | None = None
    link_template: str | None = None
    truncated_marker: _Marker | None = None
    # The document's dates and author in a JSON result, read before the listing's.
    modified_path: PathSpec | None = None
    created_path: PathSpec | None = None
    author_path: PathSpec | None = None
    date_format: DateFormat = "iso8601"
    media_type: MediaType = "text/plain"
    follow_ups: tuple[FollowUp, ...] = Field((), max_length=mapping_budget.MAX_FOLLOW_UPS)
    tombstone: Tombstone | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Fetch:
        if self._call_placeholders() - {"scope"} != {"document_id"}:
            raise ValueError("a fetch names its document, and may name the scope")
        paths = (
            self.id_path,
            self.title_path,
            self.text_path,
            self.link_path,
            self.revision_path,
            self.tags_path,
            *self.access_paths(),
            self.modified_path,
            self.created_path,
            self.author_path,
        )
        if self.result == "text":
            if any(path is not None for path in paths) or self.tombstone is not None:
                raise ValueError("a text result has no paths")
        elif self.id_path is None or self.text_frame or self.title_regex:
            raise ValueError("a JSON result names its id path, and no text frame")
        if self.title_regex is not None:
            try:
                groups = re.compile(self.title_regex).groups
            except re.error:
                groups = 0
            if groups != 1:
                raise ValueError("the title pattern has exactly one group")
        if self.link_template is not None and self.link_template.count("{id}") != 1:
            raise ValueError("the link template names the id once")
        if len({follow_up.name for follow_up in self.follow_ups}) != len(self.follow_ups):
            raise ValueError("a follow-up is named once")
        return self

    def access_paths(self) -> tuple[PathSpec | None, ...]:
        """The paths of the access list's emails, groups, domains and `anyone`."""
        return (
            self.access_emails_path,
            self.access_groups_path,
            self.access_domains_path,
            self.access_anyone_path,
        )

    def read_paths(self) -> dict[str, PathSpec]:
        """Every path the fetch reads of its result, by its key."""
        named = {
            "id_path": self.id_path,
            "title_path": self.title_path,
            "text_path": self.text_path,
            "link_path": self.link_path,
            "revision_path": self.revision_path,
            "tags_path": self.tags_path,
            "access_emails_path": self.access_emails_path,
            "access_groups_path": self.access_groups_path,
            "access_domains_path": self.access_domains_path,
            "access_anyone_path": self.access_anyone_path,
            "modified_path": self.modified_path,
            "created_path": self.created_path,
            "author_path": self.author_path,
        }
        return {key: path for key, path in named.items() if path is not None}


class Listing(_Bound):
    result: Literal["structured", "json_text"]
    # Empty, or `$`, when the result is itself the list of items.
    items_path: _ItemsPath
    id_path: PathSpec
    revision_path: PathSpec | None = None
    modified_path: PathSpec | None = None
    title_path: PathSpec | None = None
    link_path: PathSpec | None = None
    next_cursor_path: PathSpec | None = None
    # Whether a listing read to its last page names every document of the scope.
    complete: bool
    # Whether the tool can list only what changed since a time.
    changed_since: bool
    created_path: PathSpec | None = None
    author_path: PathSpec | None = None
    date_format: DateFormat = "iso8601"
    pagination: Pagination | None = None
    levels: tuple[Level, ...] = Field((), max_length=mapping_budget.MAX_LISTING_LEVELS - 1)
    tombstone: Tombstone | None = None
    # The answer that says a cursor expired: the listing starts over.
    expired_cursor: Matcher | None = None
    # The next listing by time starts this many seconds before the newest time the last
    # one saw: an upstream may list a change a little after the time it stamps on it.
    lag_s: int = Field(60, ge=0, le=3600)

    @model_validator(mode="after")
    def _coherent(self) -> Listing:
        named = self._call_placeholders()
        if named & {"document_id", "parent", "mailbox"}:
            raise ValueError("a listing names no document and no mailbox")
        _paged(
            named,
            self.items_path,
            self.next_cursor_path,
            self.pagination,
            tool=self.tool is not None,
        )
        if ("since" in named) != self.changed_since:
            raise ValueError("a listing by time has a since placeholder and declares it")
        if self.changed_since and self.modified_path is None:
            raise ValueError("a listing by time reads each item's modified time")
        return self


class Removed(_Model):
    """How a removal is learned: from a complete listing, from a fetch the upstream
    answers as not found, or not at all."""

    mode: Literal["listing", "fetch_not_found", "none"]
    not_found: Matcher | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Removed:
        if (self.mode == "fetch_not_found") != (self.not_found is not None):
            raise ValueError("only a not-found check has a not-found matcher")
        return self


MailboxType = Literal["shared", "group", "list", "resource", "user"]
CredentialScope = Literal["mailboxes", "wider", "unscoped"]
_Address = Annotated[
    str, StringConstraints(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
]


class Mailboxes(_Model):
    """A mail source's mailboxes and how the worker reads each one's evidence: one call a
    mailbox, its `mailbox` placeholder the address, its result read as `result` says. The
    type, whether it was converted from a user mailbox and what the credential reaches are
    read through their paths and named through their tables. A type or scope no table
    names, or whose path the mapping leaves out, reads as unreported: the server then reads
    the mailbox only with a person admin's attestation (type) or acknowledgement (scope).
    Without `converted_path`, or at a value `converted_from_user` does not name, the
    mailbox reads as not converted."""

    addresses: tuple[_Address, ...] = Field(..., min_length=1, max_length=500)
    call: ToolCall
    result: Literal["structured", "json_text"] = "structured"
    type_path: PathSpec | None = None
    types: dict[_Word, MailboxType] = Field(default_factory=dict, max_length=64)
    converted_path: PathSpec | None = None
    # The values at `converted_path` that say the mailbox was a user mailbox.
    converted_from_user: tuple[_Word, ...] = Field((), max_length=16)
    scope_path: PathSpec | None = None
    scopes: dict[_Word, CredentialScope] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def _coherent(self) -> Mailboxes:
        if any(a != a.lower() for a in self.addresses) or len(set(self.addresses)) != len(
            self.addresses
        ):
            raise ValueError("mailboxes: each address is written lower-cased, once")
        names = named(self.call)
        if "mailbox" not in names or not names <= {"mailbox", "scope"}:
            raise ValueError("mailboxes: the call names the mailbox placeholder, and scope at most")
        for path, table in (("type_path", self.types), ("scope_path", self.scopes)):
            if (getattr(self, path) is None) != (not table):
                raise ValueError(f"mailboxes: {path} goes with its table of values")
        if (self.converted_path is None) != (not self.converted_from_user):
            raise ValueError("mailboxes: converted_path goes with converted_from_user")
        return self


class Mapping(_Model):
    version: Literal[1, 2]
    link_origins: Annotated[tuple[str, ...], Field(max_length=32)]
    limits: Limits
    fetch: Fetch
    # Without a listing the source is the registration's selected items.
    listing: Listing | None = Field(default=None, alias="list")
    removed: Removed
    denied: Matcher | None = None
    error_states: tuple[ErrorState, ...] = Field((), max_length=16)
    # A link template with one `{id}` that names this mapping's documents by their links.
    link_pattern: _LinkPattern | None = None
    live_ops: tuple[LiveOp, ...] = Field((), max_length=32)
    pacing: Pacing | None = None
    conformance: Conformance | None = None
    # What of a fetched record may leave the worker: the keep and redact paths it is
    # read through before any path of the fetch is.
    fields: FieldsSpec | None = None
    api_version: ApiVersion | None = None
    # A mail source's mailboxes, whose evidence each turn reads and reports.
    mailboxes: Mailboxes | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Mapping:
        origins = self.link_origins
        if len(set(origins)) != len(origins) or not all(map(https_origin, origins)):
            raise ValueError("a link origin is written as https://host[:port], once")
        if self.removed.mode == "listing" and not (self.listing and self.listing.complete):
            raise ValueError("removal by listing needs a complete listing")
        found, denied = self.removed.not_found, self.denied
        if found and denied and found.is_error == denied.is_error:
            one, other = found.text_prefix, denied.text_prefix
            if one.startswith(other) or other.startswith(one):
                # One answer must never read as both: a denial is not a removal.
                raise ValueError("the not-found and denied matchers overlap")
        if len({op.name for op in self.live_ops}) != len(self.live_ops):
            raise ValueError("a live operation is named once")
        calls = (self.fetch, self.listing)
        if self.version == 1 and any(
            call is not None and "arguments" not in call.model_fields_set for call in calls
        ):
            # A version 1 call names its `arguments`; version 2 defaults them to none.
            raise ValueError("a version 1 call names its arguments")
        if self.fields is None:
            if self.fetch.result != "text" and self.fetch.text_path is None:
                raise ValueError("a JSON result without a field profile names its text path")
        else:
            _profiled(self.fetch, self.fields)
        if self.api_version is not None:
            self._version_reported()
        return self

    def _version_reported(self) -> None:
        """Refuse an API version the mapping's transport does not report: a header or a
        JSON path of an HTTP answer, a protocol server's `serverInfo`, a listing's answer
        only in a mapping that lists, and a path only in an answer read as JSON."""
        version = self.api_version
        assert version is not None
        http = {isinstance(call, HttpCall) for call in self.calls()}
        if (True in http and version.server_info) or (False in http and not version.server_info):
            raise ValueError(
                "api_version: an HTTP request reports it in a header or a JSON path, a "
                "protocol server in its serverInfo"
            )
        if version.binding is None:
            return
        bound = self.version_call
        if bound is None:
            raise ValueError("api_version: a mapping with no listing reads it in the fetch")
        if isinstance(bound, HttpCall) and bound.result != "json":
            raise ValueError("api_version: a path is read in its binding's JSON answer")

    @property
    def version_call(self) -> Call | None:
        """The call whose answer reports the API version at its path: the fetch or the
        listing its binding names. None for a version reported elsewhere or for none, and
        for a binding to a listing the mapping lacks, which its validation refuses."""
        version = self.api_version
        if version is None or version.binding is None:
            return None
        if version.binding == "fetch":
            return self.fetch.call()
        return self.listing.call() if self.listing is not None else None

    @property
    def approved_api_version(self) -> str:
        """The API version the mapping was reviewed against; '' for none named."""
        return self.api_version.value if self.api_version is not None else ""

    def calls(self) -> Iterator[Call]:
        """Every call the mapping makes: the fetch and its follow-ups, the listing and
        its levels, the live operations, and the mailboxes' evidence call."""
        yield self.fetch.call()
        yield from (follow_up.call for follow_up in self.fetch.follow_ups)
        if self.listing is not None:
            yield self.listing.call()
            yield from (level.call for level in self.listing.levels)
        yield from (op.call for op in self.live_ops)
        if self.mailboxes is not None:
            yield self.mailboxes.call


def _steps(path: PathSpec) -> tuple[Step, ...]:
    """A mapping path as a field profile's steps: an index and `[*]` step into each
    element of an array."""
    if isinstance(path, tuple):
        return path
    return tuple(
        ELEMENT if not isinstance(segment, str) else segment for segment in jsonpath.parse(path)
    )


# The fetch paths whose value is read as the upstream holds it, so no redaction may change
# it or a value inside it.
_UNREDACTED: Final = (
    "id_path",
    "revision_path",
    "modified_path",
    "created_path",
    "access_emails_path",
    "access_groups_path",
    "access_domains_path",
    "access_anyone_path",
)


def _profiled(fetch: Fetch, fields: FieldsSpec) -> None:
    """Refuse a field profile the fetch reads around: a text result, which holds no
    fields, a path the fetch reads outside `keep`, and a redaction of a value read as
    the upstream holds it. A redacted id would never equal the document's; a redacted
    revision would read the same after every upstream edit, so no edit would be sent; a
    masked date fails every document, and a dropped one is not the document's; and a
    redacted access list would name `masked` or a bare domain as a reader of a mirrored
    copy, or fail every document as a list that is missing."""
    if fetch.result == "text":
        raise ValueError("fields: a field profile reads a JSON result")
    profile = fields.profile
    read = fetch.read_paths()
    for key, path in read.items():
        if not profile.keeps(_steps(path)):
            raise ValueError(f"fields: fetch.{key} reads outside keep")
    for key in _UNREDACTED:
        if key in read and profile.redacts_within(_steps(read[key])):
            raise ValueError(f"fields: fetch.{key} is redacted")


# Every key version 2 added, as a dotted path from the mapping's root, with its default;
# `name[]` stands for each entry of a list. A version 1 mapping holds none of them (the
# budget's `version` rule), and `digest` hashes one only when its value is not its
# default.
V2_DEFAULTS: Final[abc.Mapping[str, Any]] = MappingProxyType(
    {
        "fetch.http": None,
        "fetch.modified_path": None,
        "fetch.created_path": None,
        "fetch.author_path": None,
        "fetch.date_format": "iso8601",
        "fetch.media_type": "text/plain",
        "fetch.follow_ups": [],
        "fetch.tombstone": None,
        "list.http": None,
        "list.created_path": None,
        "list.author_path": None,
        "list.date_format": "iso8601",
        "list.pagination": None,
        "list.levels": [],
        "list.tombstone": None,
        "list.expired_cursor": None,
        "list.lag_s": 60,
        "error_states": [],
        "link_pattern": None,
        "live_ops": [],
        "live_ops[].kind": "query",
        "live_ops[].credential_mode": "service",
        "live_ops[].columns": [],
        "live_ops[].item": None,
        "live_ops[].max_rows": 100,
        "live_ops[].max_result_bytes": 1_048_576,
        "pacing": None,
        "conformance": None,
        "fields": None,
        "api_version": None,
        "mailboxes": None,
    }
)
# The version 1 fetch keys a mapping is hashed without when it does not name them, so a
# mapping that reads no tags and no access list keeps the digest its sources are
# approved on.
_UNHASHED_WHEN_UNSET: Final = (
    "fetch.tags_path",
    "fetch.access_emails_path",
    "fetch.access_groups_path",
    "fetch.access_domains_path",
    "fetch.access_anyone_path",
)


def load(raw: bytes) -> Mapping:
    """Parse a mapping. `MappingRefused` names the complexity budget's rule it breaks;
    another `ValueError` names what the format does not admit."""
    mapping_budget.check(raw, V2_DEFAULTS)
    return Mapping.model_validate_json(raw)


def _drop_default(node: Any, dotted: str, default: Any) -> None:
    """Drop the key at `dotted` when it holds `default`, compared as JSON. A part
    `name[]` steps into each entry of the list at `name`, so a key of a list entry
    (`live_ops[].deadline_s`) is dropped from every entry that holds its default."""
    if not isinstance(node, dict):
        return
    head, _, rest = dotted.partition(".")
    if not rest:
        if head in node and node[head] == default:
            del node[head]
        return
    inner = node.get(head.removesuffix("[]"))
    entries = inner if head.endswith("[]") and isinstance(inner, list) else [inner]
    for entry in entries:
        _drop_default(entry, rest, default)


def digest(mapping: Mapping) -> str:
    """The mapping's identity: equal for every spelling of the same mapping. A key that
    version 2 added is hashed only when its value is not its default, so a version 1
    mapping keeps the digest its sources are approved on, and so does a version 2
    mapping when a later build adds a defaulted key. A fetch key of
    `_UNHASHED_WHEN_UNSET` that is not named is left out too."""
    dumped = mapping.model_dump(mode="json", by_alias=True)
    for dotted in _UNHASHED_WHEN_UNSET:
        _drop_default(dumped, dotted, None)
    for dotted, default in V2_DEFAULTS.items():
        _drop_default(dumped, dotted, default)
    return hashlib.sha256(canonical(dumped)).hexdigest()


def definition_digest(tool: ToolDefinition) -> str:
    """The digest a mapping pins a tool by. The description is left out: it changes
    without changing the call."""
    definition = {
        "name": tool.name,
        "inputSchema": tool.input_schema,
        "outputSchema": tool.output_schema,
        "readOnlyHint": tool.read_only,
    }
    return hashlib.sha256(canonical(definition)).hexdigest()


_NO_VALUE = object()


def fill(
    template: Any,
    values: abc.Mapping[str, Any],
    marker: str = PLACEHOLDER,
    *,
    keep_empty: bool = False,
) -> Any:
    """The template with each placeholder, `{marker: name}`, replaced by its value. A
    placeholder whose value is absent or None drops its key, or its place in a list, and
    so does one whose value is "" unless `keep_empty`."""
    if isinstance(template, dict):
        if marker in template:
            value = values.get(template[marker])
            dropped = value is None or (value == "" and not keep_empty)
            return _NO_VALUE if dropped else value
        filled = {
            key: fill(value, values, marker, keep_empty=keep_empty)
            for key, value in template.items()
        }
        return {key: value for key, value in filled.items() if value is not _NO_VALUE}
    if isinstance(template, list):
        return [
            value
            for value in (fill(item, values, marker, keep_empty=keep_empty) for item in template)
            if value is not _NO_VALUE
        ]
    return template


def fill_typed(template: Any, values: abc.Mapping[str, Any]) -> Any:
    """A live operation's template with each `{"$param": name}` replaced by its typed
    value. A parameter that is absent or None drops its key, or its place in a list;
    any other value, 0, false and "" included, goes in as it is, so the upstream never
    applies its own default in place of one the caller sent."""
    return fill(template, values, PARAM, keep_empty=True)
