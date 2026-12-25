"""Provider adapters, checked against fake SDK clients: no network."""
from types import SimpleNamespace as NS

import httpx
import pytest

from agent import context
from agent.config import Config
from agent.llm import RAW_BLOCKS, LLMError, base_endpoint, make_llm
from agent.llm.anthropic_client import from_anthropic, to_anthropic
from agent.tools import openai_tools


def test_endpoint_with_portal_path_is_reduced_to_host():
    # Azure portal shows full URLs; the SDK needs only scheme + host.
    assert base_endpoint("https://x.services.ai.azure.com/openai/v1/responses") == "https://x.services.ai.azure.com/"
    assert base_endpoint("https://x.openai.azure.com/") == "https://x.openai.azure.com/"
    assert base_endpoint(" https://x.openai.azure.com ") == "https://x.openai.azure.com/"


@pytest.mark.parametrize("var,provider,model", [
    ("AZURE_OPENAI_API_KEY", "azure", "gpt-5-mini"),
    ("OPENAI_API_KEY", "openai", "gpt-5-mini"),
    ("ANTHROPIC_API_KEY", "anthropic", "claude-opus-5-6"),
    ("AGENT_BASE_URL", "compatible", ""),
])
def test_provider_is_picked_from_the_key_that_is_set(monkeypatch, var, provider, model):
    monkeypatch.setenv(var, "http://localhost:1/v1")
    cfg = Config.from_env()
    assert (cfg.provider, cfg.model) == (provider, model)


def test_model_override_does_not_leak_to_another_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("AGENT_MODEL", "gpt-x")
    assert Config.from_env().model == "gpt-x"
    assert Config.from_env(provider="anthropic").model == "claude-opus-5-6"


@pytest.mark.parametrize("provider", ["azure", "openai", "anthropic", "compatible"])
def test_missing_credentials_are_a_clear_error(provider):
    llm = make_llm(Config(provider=provider))
    with pytest.raises(LLMError, match="missing environment variables"):
        llm.complete([], [])


def test_unknown_model_has_no_invented_price():
    assert Config(model="some-new-model").price is None
    assert Config(model="some-new-model").cost(1000, 0, 1000) == 0.0
    assert Config(model="x", price_input=1.0, price_output=2.0).cost(1_000_000, 0, 1_000_000) == 3.0


def _openai_response(**message):
    msg = NS(content=None, tool_calls=[NS(id="c1", type="function", function=NS(name="list_tables", arguments="{}"))])
    msg.__dict__.update(message)
    return NS(choices=[NS(message=msg, finish_reason="tool_calls")],
              usage=NS(prompt_tokens=100, completion_tokens=10, prompt_tokens_details=NS(cached_tokens=40),
                       completion_tokens_details=NS(reasoning_tokens=5)))


def _with_fake_client(llm, *outcomes):
    sent, queue = [], list(outcomes)

    def create(**kw):
        sent.append(kw)
        out = queue.pop(0)
        if isinstance(out, Exception):
            raise out
        return out
    llm.client = NS(chat=NS(completions=NS(create=create)))
    return sent


def test_openai_request_and_response():
    llm = make_llm(Config(provider="openai"), api_key="k")
    sent = _with_fake_client(llm, _openai_response())
    resp = llm.complete([{"role": "assistant", "content": "x", RAW_BLOCKS: [1]}], openai_tools(), max_output=500)
    assert sent[0]["max_completion_tokens"] == 500 and sent[0]["reasoning_effort"] == "medium"
    assert RAW_BLOCKS not in sent[0]["messages"][0]
    assert resp.tool_calls[0].name == "list_tables"
    assert (resp.usage.input_tokens, resp.usage.cached_tokens, resp.usage.reasoning_tokens) == (100, 40, 5)


def test_compatible_servers_get_only_the_common_parameters():
    import os
    os.environ["AGENT_BASE_URL"] = "http://localhost:11434/v1"
    try:
        llm = make_llm(Config(provider="compatible", model="qwen3"))
    finally:
        del os.environ["AGENT_BASE_URL"]
    sent = _with_fake_client(llm, _openai_response())
    llm.complete([], [])
    assert "max_tokens" in sent[0]
    assert not {"reasoning_effort", "max_completion_tokens"} & sent[0].keys()


def test_transient_errors_are_retried_and_recorded(monkeypatch):
    import openai
    monkeypatch.setattr("agent.llm.base.time.sleep", lambda s: None)
    request = httpx.Request("POST", "http://x")
    limited = openai.RateLimitError("slow down", response=httpx.Response(429, request=request), body=None)
    bad = openai.BadRequestError("no", response=httpx.Response(400, request=request), body=None)
    llm = make_llm(Config(provider="openai"), api_key="k")
    _with_fake_client(llm, limited, _openai_response())
    assert llm.complete([], []).retries[0]["error"] == "RateLimitError"
    sent = _with_fake_client(llm, bad, _openai_response())
    with pytest.raises(LLMError, match="BadRequestError"):
        llm.complete([], [])
    assert len(sent) == 1


CONVERSATION = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "q"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "a", "type": "function", "function": {"name": "run_sql", "arguments": '{"sql":"SELECT 1"}'}},
        {"id": "b", "type": "function", "function": {"name": "list_tables", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "a", "content": "ra"},
    {"role": "tool", "tool_call_id": "b", "content": "rb"},
    {"role": "assistant", "content": None},
    {"role": "user", "content": "nudge"},
]


def test_anthropic_translation():
    system, turns = to_anthropic(CONVERSATION)
    assert system == "sys"
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "user"]   # empty assistant turn dropped
    assert turns[1]["content"][0] == {"type": "tool_use", "id": "a", "name": "run_sql", "input": {"sql": "SELECT 1"}}
    assert [b["tool_use_id"] for b in turns[2]["content"]] == ["a", "b"]         # both results in one message


def test_anthropic_thinking_blocks_are_replayed_until_history_changes():
    raw = [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "tool_use", "id": "a"}]
    messages = [dict(m) for m in CONVERSATION]
    messages[2] = messages[2] | {RAW_BLOCKS: raw}
    assert to_anthropic(messages)[1][1]["content"] == raw
    assert context.compact(messages, Config(keep_recent_tool_results=0)) == 2
    assert all(RAW_BLOCKS not in m for m in messages)


def _claude(stop_reason, *content):
    return NS(stop_reason=stop_reason, content=list(content),
              usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=20))


def _tool_use():
    return NS(type="tool_use", id="t", name="run_sql", input={"sql": "SELECT 'é'"},
              model_dump=lambda **k: {"type": "tool_use"})


def test_anthropic_response():
    r = from_anthropic(_claude("tool_use", _tool_use()), [], 1.0)
    assert r.tool_calls[0].arguments == '{"sql": "SELECT \'é\'"}'
    assert (r.usage.input_tokens, r.usage.cached_tokens, r.usage.cache_write_tokens) == (130, 100, 20)
    assert r.raw_blocks


@pytest.mark.parametrize("stop", ["max_tokens", "schema_enforcement_failed"])
def test_anthropic_half_finished_calls_are_dropped(stop):
    r = from_anthropic(_claude(stop, _tool_use()), [], 1.0)
    assert r.tool_calls == [] and r.raw_blocks is None


def test_anthropic_refusal_is_an_error():
    with pytest.raises(LLMError):
        from_anthropic(_claude("refusal"), [], 1.0)


def test_anthropic_request_has_no_forced_tool_choice():
    llm = make_llm(Config(provider="anthropic", model="claude-opus-5-6"), api_key="k")
    sent = []

    def create(**kw):
        sent.append(kw)
        return _claude("tool_use", _tool_use())
    llm.client = NS(with_options=lambda **k: NS(messages=NS(create=create)))
    llm.complete(CONVERSATION, openai_tools(), {"type": "function", "function": {"name": "submit_answer"}})
    assert sent[0]["tool_choice"] == {"type": "auto"}
    assert sent[0]["output_config"] == {"effort": "medium"}
    assert all(t["strict"] and t["input_schema"]["additionalProperties"] is False for t in sent[0]["tools"])
