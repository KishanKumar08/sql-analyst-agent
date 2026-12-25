"""Every setting in one place. Any field can be set with AGENT_<NAME>."""
import os
from dataclasses import dataclass, fields

from .llm.pricing import Price, lookup_price

DEFAULT_MODELS = {
    "azure": "gpt-5-mini",
    "openai": "gpt-5-mini",
    "anthropic": "claude-opus-5-6",
    "compatible": "",            # Ollama, vLLM, OpenRouter...: you must name the model
}
_KEY_VARS = {
    "azure": "AZURE_OPENAI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "compatible": "AGENT_BASE_URL",
}


def detect_provider() -> str:
    """The first provider whose credentials are set; azure if none are."""
    return next((p for p, var in _KEY_VARS.items() if os.getenv(var)), "azure")


@dataclass
class Config:
    # --- model -----------------------------------------------------------
    provider: str = "azure"                # azure | openai | anthropic | compatible
    model: str = "gpt-5-mini"              # for azure: the deployment name
    reasoning_effort: str = "medium"       # minimal | low | medium | high
    max_completion_tokens: int = 4000      # per call; includes reasoning tokens
    request_timeout_s: float = 60.0
    max_retries: int = 4                   # on 429 / 5xx / network errors

    # USD per 1M tokens. None = look the model up in agent/llm/pricing.py.
    price_input: float = None
    price_cached_input: float = None
    price_output: float = None

    # --- run budgets ------------------------------------------------------
    max_turns: int = 15                    # one turn = one model call
    max_tokens: int = 200_000              # input + output, summed over the run
    max_cost_usd: float = 0.10
    max_wall_s: float = 180.0
    # Fraction of each budget held back so a final "submit what you have"
    # call can still run after exploration stops.
    finalize_reserve: float = 0.15

    # --- database limits --------------------------------------------------
    query_timeout_s: float = 5.0
    max_rows: int = 200                    # rows fetched from SQLite per query
    max_cell_chars: int = 200

    # --- context management -----------------------------------------------
    rows_to_model: int = 50                # rows of a result the model actually sees
    max_tool_result_chars: int = 6000
    compact_after_tokens: int = 16_000     # prompt size that triggers compaction
    keep_recent_tool_results: int = 4      # newest results never compacted
    schema_in_prompt: bool = True
    max_schema_chars: int = 12_000
    schema_sample_rows: int = 2            # example rows per table in the preloaded schema
    mask_contacts: bool = True             # hide emails/phones in sample rows sent to the model

    # --- answer checks ------------------------------------------------------
    check_numbers: bool = True             # trace every number in the answer to a query result

    # --- output ------------------------------------------------------------
    trace_dir: str = "traces"

    @classmethod
    def from_env(cls, **overrides) -> "Config":
        overrides = {k: v for k, v in overrides.items() if v is not None}
        cfg = cls()
        cfg.provider = overrides.get("provider") or os.getenv("AGENT_PROVIDER") or detect_provider()
        if cfg.provider not in DEFAULT_MODELS:
            raise ValueError(f"unknown provider '{cfg.provider}'; use one of {', '.join(DEFAULT_MODELS)}")
        cfg.model = DEFAULT_MODELS[cfg.provider]
        if cfg.provider == "azure" and os.getenv("AZURE_OPENAI_DEPLOYMENT"):
            cfg.model = os.environ["AZURE_OPENAI_DEPLOYMENT"]
        # AGENT_MODEL belongs to the provider the environment selects. If the
        # caller picked another provider, that model name would be wrong there.
        env_provider = os.getenv("AGENT_PROVIDER") or detect_provider()
        for f in fields(cls):
            raw = os.getenv(f"AGENT_{f.name.upper()}")
            if not raw or f.name == "provider" or (f.name == "model" and cfg.provider != env_provider):
                continue
            if f.type is bool:
                value = raw.strip().lower() in ("1", "true", "yes", "on")
            elif f.type in (int, float):
                value = f.type(raw)
            else:
                value = raw
            setattr(cfg, f.name, value)
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg

    @property
    def price(self) -> Price | None:
        """None when we don't know what this model costs."""
        if self.price_input is not None and self.price_output is not None:
            cached = self.price_cached_input
            return Price(self.price_input, self.price_input if cached is None else cached, self.price_output)
        return lookup_price(self.provider, self.model)

    def cost(self, input_tokens: int, cached_tokens: int, output_tokens: int,
             cache_write_tokens: int = 0) -> float:
        """USD, or 0.0 for a model with no known price (see `price`)."""
        p = self.price
        if p is None:
            return 0.0
        fresh = max(input_tokens - cached_tokens - cache_write_tokens, 0)
        return (fresh * p.input
                + cached_tokens * p.cached_input
                + cache_write_tokens * p.input * p.cache_write_multiplier
                + output_tokens * p.output) / 1_000_000
