"""Model providers. `make_llm` picks one from the config."""
from .base import RAW_BLOCKS, LLMError, LLMResponse, ToolCall, Usage, to_json
from .openai_client import OpenAILLM, base_endpoint

__all__ = ["RAW_BLOCKS", "LLMError", "LLMResponse", "ToolCall", "Usage", "to_json",
           "OpenAILLM", "base_endpoint", "make_llm"]


def make_llm(cfg, api_key: str | None = None):
    """`api_key` overrides the environment (a key typed into the web UI)."""
    if cfg.provider == "anthropic":
        from .anthropic_client import AnthropicLLM
        return AnthropicLLM(cfg, api_key)
    return OpenAILLM(cfg, api_key)
