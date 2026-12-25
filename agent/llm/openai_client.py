"""
Chat Completions adapter: OpenAI, Azure OpenAI, and any server that speaks
the same protocol (Ollama, vLLM, LM Studio, OpenRouter, ...).
"""
import os

from .base import RAW_BLOCKS, LLMError, LLMResponse, ToolCall, Usage, with_retries


class OpenAILLM:
    def __init__(self, cfg, api_key: str | None = None):
        self.cfg = cfg
        # Missing credentials are reported on the first call, not here, so the
        # run still goes through the loop and ends with valid JSON and a trace.
        self.setup_error = None
        self.client = self._build_client(api_key)

    def _missing(self, *names) -> None:
        self.setup_error = f"missing environment variables: {', '.join(names)} (see .env.example)"

    def _build_client(self, api_key):
        from openai import AzureOpenAI, OpenAI

        provider = self.cfg.provider
        if not self.cfg.model:
            self.setup_error = "no model chosen: set AGENT_MODEL"
            return None
        if provider == "azure":
            key = api_key or os.getenv("AZURE_OPENAI_API_KEY")
            endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
            missing = [n for n, v in (("AZURE_OPENAI_ENDPOINT", endpoint), ("AZURE_OPENAI_API_KEY", key)) if not v]
            if missing:
                return self._missing(*missing)
            return AzureOpenAI(azure_endpoint=base_endpoint(endpoint), api_key=key, max_retries=0,
                               api_version=os.getenv("AZURE_OPENAI_API_VERSION", "2025-04-01-preview"))
        if provider == "compatible":
            url = os.getenv("AGENT_BASE_URL")
            if not url:
                return self._missing("AGENT_BASE_URL")
            # Local servers ignore the key but the SDK insists on one.
            return OpenAI(base_url=url, api_key=api_key or os.getenv("AGENT_API_KEY") or "none", max_retries=0)
        key = api_key or os.getenv("OPENAI_API_KEY")
        if not key:
            return self._missing("OPENAI_API_KEY")
        # Explicit base_url, so a stray OPENAI_BASE_URL can't redirect the key.
        return OpenAI(base_url="https://api.openai.com/v1", api_key=key, max_retries=0)

    def _request(self, messages, tools, tool_choice, max_output) -> dict:
        req = {
            "model": self.cfg.model,
            "messages": [{k: v for k, v in m.items() if k != RAW_BLOCKS} for m in messages],
            "tools": tools,
            "tool_choice": tool_choice,
        }
        limit = max_output or self.cfg.max_completion_tokens
        if self.cfg.provider == "compatible":
            req["max_tokens"] = limit   # the older name is the one these servers all know
        else:
            req |= {"max_completion_tokens": limit, "parallel_tool_calls": True,
                    "reasoning_effort": self.cfg.reasoning_effort}
        return req

    def complete(self, messages, tools, tool_choice="auto", deadline: float | None = None,
                 max_output: int | None = None) -> LLMResponse:
        import openai

        if self.setup_error:
            raise LLMError(self.setup_error)
        req = self._request(messages, tools, tool_choice, max_output)
        resp, retries, latency_ms = with_retries(
            lambda timeout: self.client.chat.completions.create(**req, timeout=timeout),
            retryable=(openai.RateLimitError, openai.APIConnectionError, openai.InternalServerError),
            fatal=openai.APIError, cfg=self.cfg, deadline=deadline)

        if not resp.choices:
            raise LLMError("the model returned no choices")
        choice, u = resp.choices[0], resp.usage
        usage = Usage()
        if u:
            usage = Usage(
                input_tokens=u.prompt_tokens,
                cached_tokens=(u.prompt_tokens_details.cached_tokens or 0) if u.prompt_tokens_details else 0,
                output_tokens=u.completion_tokens,
                reasoning_tokens=(u.completion_tokens_details.reasoning_tokens or 0)
                if u.completion_tokens_details else 0,
            )
        calls = [ToolCall(tc.id, tc.function.name, tc.function.arguments)
                 for tc in (choice.message.tool_calls or []) if tc.type == "function"]
        return LLMResponse(content=choice.message.content, tool_calls=calls, usage=usage,
                           finish_reason=choice.finish_reason, latency_ms=latency_ms, retries=retries)


def base_endpoint(url: str) -> str:
    """The Azure portal shows a full URL; the SDK wants only scheme and host."""
    from urllib.parse import urlsplit
    parts = urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc}/"
