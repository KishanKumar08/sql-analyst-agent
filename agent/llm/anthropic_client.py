"""
Claude adapter. The loop speaks the Chat Completions message format, so this
file translates in both directions.

Two things differ from the OpenAI adapter:
  - Current Claude models refuse a forced tool_choice. The loop's final call
    already says "submit_answer only" in its prompt, so `auto` is used.
  - Claude returns signed thinking blocks that should be sent back unchanged,
    and that stop being valid if earlier history is edited. We replay them,
    and the loop drops them when it compacts old tool results.
"""
import json
import os

from .base import RAW_BLOCKS, LLMError, LLMResponse, ToolCall, Usage, with_retries


class AnthropicLLM:
    def __init__(self, cfg, api_key: str | None = None):
        import anthropic

        self.cfg = cfg
        key = api_key or os.getenv("ANTHROPIC_API_KEY")
        self.setup_error = None if key else "missing environment variables: ANTHROPIC_API_KEY (see .env.example)"
        self.client = anthropic.Anthropic(api_key=key, max_retries=0) if key else None

    def complete(self, messages, tools, tool_choice="auto", deadline: float | None = None,
                 max_output: int | None = None) -> LLMResponse:
        import anthropic

        if self.setup_error:
            raise LLMError(self.setup_error)
        system, turns = to_anthropic(messages)
        effort = {"minimal": "low"}.get(self.cfg.reasoning_effort, self.cfg.reasoning_effort)
        req = {
            "model": self.cfg.model,
            "max_tokens": max_output or self.cfg.max_completion_tokens,
            "system": system,
            "messages": turns,
            "tools": [to_anthropic_tool(t) for t in tools],
            "tool_choice": {"type": "auto"},
            "output_config": {"effort": effort},
            "cache_control": {"type": "ephemeral"},
        }
        resp, retries, latency_ms = with_retries(
            lambda timeout: self.client.with_options(timeout=timeout).messages.create(**req),
            retryable=(anthropic.RateLimitError, anthropic.APIConnectionError, anthropic.InternalServerError),
            fatal=anthropic.APIError, cfg=self.cfg, deadline=deadline)
        return from_anthropic(resp, retries, latency_ms)


def to_anthropic_tool(tool: dict) -> dict:
    f = tool["function"]
    return {"name": f["name"], "description": f["description"],
            "input_schema": f["parameters"], "strict": True}


def to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """Chat Completions messages -> (system, Anthropic messages)."""
    system, out = "", []
    for m in messages:
        if m["role"] == "system":
            system = m["content"]
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            # All results of one turn must be in a single user message.
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m["role"] == "assistant":
            blocks = m.get(RAW_BLOCKS)
            if not blocks:
                blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                blocks += [{"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                            "input": json.loads(tc["function"]["arguments"] or "{}")}
                           for tc in m.get("tool_calls") or []]
            if blocks:   # an empty assistant message is rejected
                out.append({"role": "assistant", "content": blocks})
        else:
            out.append({"role": "user", "content": m["content"]})
    return system, out


def from_anthropic(resp, retries, latency_ms) -> LLMResponse:
    if resp.stop_reason == "refusal":
        raise LLMError("the model declined this request")
    u = resp.usage
    read, written = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
    usage = Usage(input_tokens=u.input_tokens + read + written, cached_tokens=read,
                  output_tokens=u.output_tokens, cache_write_tokens=written)
    text = "".join(b.text for b in resp.content if b.type == "text") or None
    # Any other stop (max_tokens, schema_enforcement_failed) can leave a
    # half-written call, which must be neither run nor replayed.
    complete = resp.stop_reason == "tool_use"
    calls = [ToolCall(b.id, b.name, json.dumps(b.input, ensure_ascii=False))
             for b in resp.content if b.type == "tool_use"] if complete else []
    return LLMResponse(content=text, tool_calls=calls, usage=usage,
                       finish_reason="length" if resp.stop_reason == "max_tokens" else resp.stop_reason,
                       latency_ms=latency_ms, retries=retries,
                       raw_blocks=[b.model_dump(exclude_none=True) for b in resp.content] if complete else None)
