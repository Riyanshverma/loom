"""The outbound screen operations the registry serves; wire models are in
models_content_screen.py."""

from __future__ import annotations

from server.knowledge.api.models_content_screen import (
    ContentScreenInput,
    ContentScreenOutput,
    ContentScreenTermsListInput,
    ContentScreenTermsListOutput,
    ContentScreenTermsSetInput,
    ContentScreenTermsSetOutput,
)
from server.knowledge.app.content_screen import (
    handle_content_screen,
    handle_content_screen_terms_list,
    handle_content_screen_terms_set,
)
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

# A host's check before it posts: a reader of the namespace it acts in, under the org's terms.
content_screen = Operation(
    name="content.screen",
    maturity="experimental",
    input_model=ContentScreenInput,
    output_model=ContentScreenOutput,
    handler=handle_content_screen,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # One verdict on the text: a host posts `redacted` as served, so a cut would post part
    # of it, and a replay would screen the text again and may ask the classifier again.
    # An answer past the reply budget is refused, never cut.
    reply_shape=ReplyShape(kind="whole", narrow=("text",)),
)

# Org-wide: the org admin of the org named, never a namespace's admin.
content_screen_terms_set = Operation(
    name="content.screen_terms.set",
    maturity="experimental",
    input_model=ContentScreenTermsSetInput,
    output_model=ContentScreenTermsSetOutput,
    handler=handle_content_screen_terms_set,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=True,
    skip_namespace_authz=True,
)

content_screen_terms_list = Operation(
    name="content.screen_terms.list",
    maturity="experimental",
    input_model=ContentScreenTermsListInput,
    output_model=ContentScreenTermsListOutput,
    handler=handle_content_screen_terms_list,
    idempotent=True,
    required_role=Role.ORG_ADMIN,
    audit=False,
    skip_namespace_authz=True,
)


OPERATIONS: list[Operation] = [content_screen, content_screen_terms_set, content_screen_terms_list]
