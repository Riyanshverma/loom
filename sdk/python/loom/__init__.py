"""loom — Python SDK for the Loom Control Plane.

Primary surface:
- `Datapack(org, namespace)` — the encapsulating unit for an agentic app
- `Agent(org, namespace, agent)` — one runnable agent inside a datapack
- `login()` / `logout()` / `whoami()` — sign in once (`loom login`); every
  Agent given no api_key then uses the stored, self-refreshing session

A Datapack holds the (org, namespace) tuple plus platform defaults
(base_url, api_key, timeout) so `.agent(name)` spawns Agents without
repeating those. Every Agent has a client per wire-op group:
`.memory / .working_memory / .knowledge / .conversations / .profile /
.context / .facts / .learnings / .conflicts / .blacklist / .grants /
.erasure / .cost / .audit / .namespaces / .procedure / .run /
.tasks / .policy / .decision / .calibration / .briefs / .code / .tracker`,
and `.assistant` asks the Loom assistant (`stream` / `ask`).
"""

from loom._canonical_json import canonical_json
from loom._version import __version__
from loom.agent import Agent
from loom.assistant import (
    AssistantAnswer,
    AssistantChart,
    AssistantChoice,
    AssistantCitation,
    AssistantClarification,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantNotChecked,
    AssistantProgress,
    AssistantStep,
    AssistantText,
    AssistantTextRetry,
    AssistantUsage,
    ChartDropped,
)
from loom.audience import (
    WITHHELD_FOR_AUDIENCE,
    Postable,
    asker_note,
    choose_audience,
    postable,
    within,
)
from loom.capabilities import Capabilities
from loom.client import OpsClient
from loom.credentials import login, logout, whoami
from loom.datapack import Datapack
from loom.delegation import DelegatedToken, DelegationClient, GrantStore, MemoryGrantStore
from loom.errors import (
    INVALID_RESPONSE_CODE,
    NETWORK_ERROR_CODE,
    AnswerAlreadyStarted,
    AuthInsufficient,
    AuthInvalid,
    BackendUnavailable,
    DelegationRequired,
    ErrorCategory,
    IdempotentConflict,
    LabelRefused,
    Locked,
    LoomError,
    NotAppliedError,
    NotFound,
    OlderReplicaError,
    PastTimeNotAnswered,
    PreconditionFailed,
    PrivateNotKept,
    RateLimited,
    SecretRefused,
    ValidationError,
    WrongCell,
)
from loom.publication import PartResult, Publication, PublicationError, PublicationSet
from loom.push_session import (
    PushDocument,
    PushError,
    PushNotDue,
    PushResult,
    PushSession,
    PushTurnExpired,
)
from loom.questions import Question
from loom.retry import DEFAULT_RETRY_POLICY, RetryPolicy
from loom.session import Resumed, Session
from loom.sync import SyncAgent
from loom.token import ROLE_RANK, TokenClaims, decode_token_claims
from loom.tools import LOOM_TOOL_SPECS, AgentTools, ToolSource, tool_definitions
from loom.toolset_tools import ToolsetTools
from loom.transport import CallResult, RateLimit

__all__ = [
    "INVALID_RESPONSE_CODE",
    "LOOM_TOOL_SPECS",
    "NETWORK_ERROR_CODE",
    "ROLE_RANK",
    "WITHHELD_FOR_AUDIENCE",
    "Agent",
    "AgentTools",
    "AnswerAlreadyStarted",
    "AssistantAnswer",
    "AssistantChart",
    "AssistantChoice",
    "AssistantCitation",
    "AssistantClarification",
    "AssistantCompletion",
    "AssistantHistoryUsed",
    "AssistantNotChecked",
    "AssistantProgress",
    "AssistantStep",
    "AssistantText",
    "AssistantTextRetry",
    "AssistantUsage",
    "AuthInsufficient",
    "AuthInvalid",
    "BackendUnavailable",
    "CallResult",
    "Capabilities",
    "ChartDropped",
    "Datapack",
    "DelegatedToken",
    "DelegationClient",
    "DelegationRequired",
    "ErrorCategory",
    "GrantStore",
    "IdempotentConflict",
    "LabelRefused",
    "Locked",
    "LoomError",
    "MemoryGrantStore",
    "NotAppliedError",
    "NotFound",
    "OlderReplicaError",
    "OpsClient",
    "PartResult",
    "PastTimeNotAnswered",
    "Postable",
    "PreconditionFailed",
    "PrivateNotKept",
    "Publication",
    "PublicationError",
    "PublicationSet",
    "PushDocument",
    "PushError",
    "PushNotDue",
    "PushResult",
    "PushSession",
    "PushTurnExpired",
    "Question",
    "DEFAULT_RETRY_POLICY",
    "RateLimit",
    "RateLimited",
    "Resumed",
    "RetryPolicy",
    "SecretRefused",
    "Session",
    "SyncAgent",
    "TokenClaims",
    "ToolSource",
    "ToolsetTools",
    "ValidationError",
    "WrongCell",
    "__version__",
    "asker_note",
    "canonical_json",
    "choose_audience",
    "decode_token_claims",
    "login",
    "logout",
    "postable",
    "tool_definitions",
    "whoami",
    "within",
]
