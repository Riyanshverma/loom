"""Tell an embedding provider that is down from texts it does not answer.

A call the provider did not answer after the client's own retries
(`ProviderUnavailableError`: no connection, a timeout, a 429 or a 5xx) does not say which
it is: one text can draw a 5xx or a timeout every time. The embedding recovery workers
then send a probe (`Outage.probe`), and count the probes left unanswered since the
provider last answered a call.
"""

from __future__ import annotations

from typing import Any

from server.clients._http_errors import CredentialsRefused, refused_key
from server.core.errors import ProviderUnavailableError
from server.embedding._provider import EmbedderInputTooLarge
from server.llm import customer
from server.observability.genai import uncached

# The text of the probe: one word every embedding model answers, as the boot check of the
# embedding dimension sends.
PROBE_TEXT = "loom"

# After a probe the provider answered, this many texts sent alone that it does not answer
# send no probe of their own, and the next one does: a probe after each would cost a
# provider that answers the probe but no real text two calls a text, and none would leave
# every text after a provider that went down to wait out the client's retries.
# not a setting: only trades calls between those two cases, nothing a deployment sizes
UNPROBED_TEXTS = 4


def refused_text(e: BaseException) -> str:
    """Why `e` may be about one text, for the log, or "" when it is every text's: too long
    for the model by the embedder's own count (its class), or the provider's status for a
    400, 413 or 422 whose body does not name the key, or for any 403 (a proxy in front of
    the provider can answer one text's content 403). A provider that refuses every request
    answers the same (an unknown model, a parameter it does not take, an account without
    access), so a caller sends a plain word before it blames the text. Anything else (a
    refused key, a hold, an outage, a malformed answer, missing credentials) is every
    text's."""
    if isinstance(e, EmbedderInputTooLarge):
        return type(e).__name__
    status = getattr(getattr(e, "response", None), "status_code", None)
    return str(status) if status in (400, 403, 413, 422) and not refused_key(e) else ""


async def send_probe(embedder: Any) -> None:
    """Embeds `PROBE_TEXT` alone at the provider, past every cache (`uncached`): a vector an
    earlier call cached for the request's org would answer for a provider that is down. One
    word is under every model's input limit, so the probe takes no cut (`fit_inputs`)."""
    with uncached():
        await embedder.embed_many([PROBE_TEXT])


class Outage:
    """The probes a pass sent that the provider did not answer after the client's own
    retries, since it last answered a call. Any answer counts, a vector or a refusal such
    as a 400: the provider is up."""

    def __init__(self) -> None:
        self.probes_unanswered = 0
        # The failure the last of them ended on, for the pass's failed leg.
        self.error: ProviderUnavailableError | None = None
        # The texts not answered alone that may still go without a probe (`left_alone`):
        # `UNPROBED_TEXTS` after an answered probe, none after an answered call or an
        # unanswered probe.
        self._unprobed = 0

    @property
    def down(self) -> bool:
        """A probe went unanswered, and no call was answered since."""
        return self.probes_unanswered > 0

    def answered(self) -> None:
        self.probes_unanswered = 0
        self._unprobed = 0

    async def probe(self, embedder: Any) -> bool:
        """Sends `PROBE_TEXT` alone after a call the provider did not answer, records the
        outcome, and says whether the provider answered. An answer says the call's texts
        were the cause: a batch is then isolated, and a text sent alone waits with no
        attempt spent. No answer counts toward `down`. A refused key or a held call is
        raised as the call's own would be; any other answer says the provider answers."""
        try:
            await send_probe(embedder)
        except ProviderUnavailableError as e:
            self.probes_unanswered += 1
            self.error = e
            self._unprobed = 0
            return False
        except customer.HOLDS:
            raise
        except Exception as e:  # noqa: BLE001 — an answer, if not a vector: the provider is up
            if refused := refused_key(e):
                raise CredentialsRefused(refused) from None
        self.answered()
        self._unprobed = UNPROBED_TEXTS
        return True

    async def left_alone(self, embedder: Any) -> bool:
        """Says whether a text sent alone that the provider did not answer is the cause, so
        it waits with no attempt spent: yes while texts may still go without a probe since
        the last answered one (`UNPROBED_TEXTS`), else when the provider answers a probe
        (`probe`)."""
        if self._unprobed:
            self._unprobed -= 1
            return True
        return await self.probe(embedder)
