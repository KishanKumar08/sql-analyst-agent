"""
List prices in USD per 1M tokens, used for cost estimates and the cost budget.

Only models whose price has been checked are here. For anything else the
cost is reported as unknown rather than guessed: set AGENT_PRICE_INPUT and
AGENT_PRICE_OUTPUT (and AGENT_PRICE_CACHED_INPUT) to turn it on.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    cached_input: float
    output: float
    cache_write_multiplier: float = 1.25


_OPENAI = {
    "gpt-5-mini": Price(0.25, 0.025, 2.00),          # checked Oct 2026
}
_PRICES = {
    "azure": _OPENAI,
    "openai": _OPENAI,
    "anthropic": {                                   # checked Dec 2026
        "claude-opus-5-6": Price(4.00, 0.20, 20.00),
        "claude-sonnet-5-6": Price(2.00, 0.10, 10.00),
        "claude-haiku-5-5": Price(0.10, 0.01, 0.50),
    },
}


def lookup_price(provider: str, model: str) -> Price | None:
    return _PRICES.get(provider, {}).get(model)
