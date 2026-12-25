"""What the loop needs from a model, whichever provider is behind it."""
import json
import random
import time
from dataclasses import dataclass, field

# Extra key on assistant messages; never sent to a provider under this name.
RAW_BLOCKS = "_raw_blocks"


class LLMError(Exception):
    """
    Model call failed in a way retrying won't fix (or retries ran out).
    """


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

@dataclass
class Usage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_tokens: int = 0    # Anthropic bills these above the input price


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall]
    usage: Usage
    finish_reason: str
    latency_ms: float
    retries: list[dict] = field(default_factory=list)
    # The provider's own content blocks, for providers that want them replayed
    # unchanged on the next turn (Anthropic thinking blocks).
    raw_blocks: list | None = None

    def as_message(self) -> dict:
        msg = {
            "role": "assistant",
            "content": self.content
        }
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments}
                }
                for tc in self.tool_calls
            ]
        if self.raw_blocks:
            msg[RAW_BLOCKS] = self.raw_blocks
        return msg


def with_retries(call, retryable: tuple, fatal: type, cfg, deadline: float | None):
    """
    Run `call(timeout_s)`, retrying transient failures until the run's
    deadline. SDK retries are turned off so that every retry is recorded in
    the trace and none can outlive the run. Returns (response, retries,
    latency_ms); raises LLMError.
    """
    retries, attempt = [], 0
    while True:
        remaining = (deadline - time.monotonic()) if deadline else cfg.request_timeout_s
        if remaining <= 1:
            raise LLMError("no wall-clock time left for a model call")
        started = time.monotonic()
        try:
            resp = call(min(cfg.request_timeout_s, remaining))
            return resp, retries, round((time.monotonic() - started) * 1000, 1)
        except retryable as e:
            attempt += 1
            wait = _retry_after(e) or min(2 ** attempt, 20) + random.random()
            retries.append({"attempt": attempt, "error": type(e).__name__, "wait_s": round(wait, 1)})
            left = (deadline - time.monotonic()) if deadline else float("inf")
            if attempt > cfg.max_retries or wait > left - 2:
                raise LLMError(f"{type(e).__name__} after {attempt} attempt(s): {e}") from None
            time.sleep(wait)
        except fatal as e:
            # 400s (bad request, content filter, auth) won't get better on retry.
            raise LLMError(f"{type(e).__name__}: {e}") from None


def _retry_after(e) -> float | None:
    try:
        return float(e.response.headers.get("retry-after"))
    except Exception:
        return None


def to_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))
