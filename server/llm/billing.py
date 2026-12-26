"""What a model call was billed for: each request's tokens, booked to the ledger and
recorded on that request's span as its reply is read. The OpenAI client (and so
`LocalLLMClient`) and the Anthropic client may send a call more than once, a starved reply
re-sent with room or a retried failure. The Vertex client books each request through a
`Billed` of its own. Each client maps its replies into a `Usage`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from server.observability.genai import ProviderCall


@dataclass
class Usage:
    """One request's tokens, split as the ledger prices them: the prompt's uncached share,
    the output, the prompt's share read from the provider's prompt cache, and the shares
    written to it (Anthropic's 5-minute and 1-hour writes), and `reasoning`, the output's
    reasoning share where the provider reports it. The assistant's streamed turns report
    theirs in it too (`server.llm.agent.Turn`)."""

    input: int
    output: int
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    reasoning: int | None = None

    @property
    def total_input(self) -> int:
        """The whole prompt with its cache reads and writes inside, as the OpenAI wire
        reports it; the dollars are priced from the split."""
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h


@dataclass
class Billed:
    """The usage of each request a call was billed for, and what the ledger booked."""

    # The price-table name the call reports under (`named_price`).
    price_model: str
    # The call whose open request each reply is recorded on.
    gen: ProviderCall
    sent: list[Usage] = field(default_factory=list)

    def add(self, u: Usage) -> None:
        """Books `u` as soon as its reply is read, before the call sends again: an answer's
        tool budget settles a charge on the latest send (`provider_budget.observed`), so a
        reply booked after its re-send would settle on the re-send. One ledger entry per
        request, since a long-context rate applies to one request's prompt, and the
        request's span, still open, carries the same usage and cost."""
        from server.observability.cost_accumulator import is_priced, report_llm

        self.sent.append(u)
        # What the ledger booked: nothing when the booking raised, so the span agrees.
        cost = 0.0
        try:
            cost = report_llm(
                self.price_model,
                u.input,
                u.output,
                cache_read=u.cache_read,
                cache_write_5m=u.cache_write_5m,
                cache_write_1h=u.cache_write_1h,
            )
        except Exception:  # noqa: BLE001 — cost attribution must not fail the call
            pass
        # Fail-quiet itself, so it never replaces the call's own error.
        self.gen.record_usage(
            u.total_input,
            u.output,
            priced=is_priced(self.price_model),
            cached_input_tokens=u.cache_read,
            cache_write_5m_tokens=u.cache_write_5m,
            cache_write_1h_tokens=u.cache_write_1h,
            reasoning_tokens=u.reasoning,
            price_model=self.price_model,
            cost_usd=cost,
        )

    def total(self) -> Usage:
        """The tokens of every request the call sent; at least one was. No reasoning share:
        the ledger does not price it apart."""
        return Usage(
            input=sum(u.input for u in self.sent),
            output=sum(u.output for u in self.sent),
            cache_read=sum(u.cache_read for u in self.sent),
            cache_write_5m=sum(u.cache_write_5m for u in self.sent),
            cache_write_1h=sum(u.cache_write_1h for u in self.sent),
        )
