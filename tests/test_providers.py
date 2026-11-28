"""Testes da Fase 1: contrato neutro, tradutores bidirecionais e adaptadores."""
from __future__ import annotations

import httpx
import pytest

from osquestreis.config import ModelConfig, ProviderConfig
from osquestreis.errors import (
    AuthError,
    ContentBlockedError,
    OverloadedError,
    QuotaExhaustedError,
    RateLimitedError,
)
from osquestreis.providers import (
    FakeProvider,
    FakeScriptStep,
    OllamaAdapter,
    OpenAICompatAdapter,
    create_provider,
    list_registered_providers,
    make_fake_provider,
)
from osquestreis.providers.anthropic_adapter import (
    parse_anthropic_rate_headers,
    to_anthropic_messages,
    to_anthropic_tools,
)
from osquestreis.providers.gemini_adapter import to_gemini_contents
from osquestreis.providers.openai_adapter import (
    from_openai_dict,
    parse_openai_rate_headers,
    to_openai_messages,
    to_openai_tools,
)
from osquestreis.types import (
    CompletionRequest,
    ConfidenceLevel,
    ImageBlock,
    Message,
    ModelCapabilities,
    Role,
    TextBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
)


def test_registered_providers_include_all_five_and_fake():
    reg = list_registered_providers()
    for name in ("anthropic", "openai", "gemini", "ollama", "openai_compat", "fake"):
        assert name in reg


def test_neutral_translators_anthropic_openai_gemini():
    msgs = [
        Message(
            role=Role.USER,
            content=[
                TextBlock(text="Descreva esta imagem"),
                ImageBlock(media_type="image/png", data_base64="AAAA"),
            ],
        ),
        Message(
            role=Role.ASSISTANT,
            content=[
                TextBlock(text="Vou chamar ferramenta"),
                ToolUseBlock(id="call_1", name="somar", input={"a": 1, "b": 2}),
            ],
        ),
        Message(
            role=Role.TOOL,
            content=[ToolResultBlock(tool_use_id="call_1", content="3", is_error=False)],
        ),
    ]
    tools = [
        ToolSpec(
            name="somar",
            description="Soma dois números",
            input_schema={"type": "object", "properties": {"a": {"type": "integer"}}},
        )
    ]

    anth_msgs = to_anthropic_messages(msgs)
    assert anth_msgs[0]["content"][1]["type"] == "image"
    assert anth_msgs[1]["content"][1]["type"] == "tool_use"
    assert anth_msgs[2]["role"] == "user"
    assert anth_msgs[2]["content"][0]["type"] == "tool_result"
    assert to_anthropic_tools(tools)[0]["name"] == "somar"

    oai_msgs = to_openai_messages(msgs, system="Você é útil")
    assert oai_msgs[0] == {"role": "system", "content": "Você é útil"}
    assert oai_msgs[2]["tool_calls"][0]["function"]["name"] == "somar"
    assert oai_msgs[3]["role"] == "tool"
    assert to_openai_tools(tools)[0]["function"]["name"] == "somar"

    gem_contents = to_gemini_contents(msgs)
    assert gem_contents[1]["role"] == "model"
    assert gem_contents[1]["parts"][1]["function_call"]["name"] == "somar"
    assert gem_contents[2]["parts"][0]["function_response"]["response"]["content"] == "3"


def test_rate_limit_header_parsers():
    rl_a = parse_anthropic_rate_headers(
        {
            "anthropic-ratelimit-requests-remaining": "42",
            "anthropic-ratelimit-requests-limit": "50",
            "anthropic-ratelimit-tokens-remaining": "9000",
            "anthropic-ratelimit-tokens-limit": "10000",
            "anthropic-ratelimit-tokens-reset": "2026-11-28T18:00:00Z",
        }
    )
    assert rl_a is not None
    assert rl_a.remaining_requests == 42
    assert rl_a.remaining_tokens == 9000
    assert rl_a.confidence == ConfidenceLevel.DA_API

    rl_o = parse_openai_rate_headers(
        {
            "x-ratelimit-remaining-requests": "10",
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-tokens": "50000",
            "x-ratelimit-limit-tokens": "100000",
        }
    )
    assert rl_o is not None
    assert rl_o.remaining_requests == 10
    assert rl_o.limit_tokens == 100000


def test_from_openai_dict_tool_calls():
    raw = {
        "id": "chatcmpl-1",
        "model": "gpt-test",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "tc_1",
                            "type": "function",
                            "function": {"name": "somar", "arguments": '{"a": 2, "b": 3}'},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    resp = from_openai_dict(raw, "openai", "gpt-test", 12.5)
    assert resp.stop_reason == "tool_use"
    assert resp.tool_uses()[0].input == {"a": 2, "b": 3}
    assert resp.usage.total_tokens == 18
    assert resp.usage.confidence == ConfidenceLevel.DA_API


@pytest.mark.asyncio
async def test_fake_provider_script_errors_and_streaming():
    prov = make_fake_provider(
        "p1",
        script=[
            FakeScriptStep(text="olá mundo", input_tokens=10, output_tokens=5),
            FakeScriptStep(error="rate_limit", retry_after=1.5),
            FakeScriptStep(error="quota_exhausted"),
            FakeScriptStep(error="overloaded"),
            FakeScriptStep(error="auth"),
            FakeScriptStep(error="blocked"),
        ],
    )
    req = CompletionRequest(model="fake-model", messages=[Message.text(Role.USER, "oi")])

    chunks = [c async for c in prov.stream(req)]
    assert "".join(c.text_delta for c in chunks) == "olá mundo"

    with pytest.raises(RateLimitedError) as exc_rl:
        await prov.complete(req)
    assert exc_rl.value.retry_after == 1.5

    with pytest.raises(QuotaExhaustedError):
        await prov.complete(req)
    with pytest.raises(OverloadedError):
        await prov.complete(req)
    with pytest.raises(AuthError):
        await prov.complete(req)
    with pytest.raises(ContentBlockedError):
        await prov.complete(req)

    # Mutação de capacidades
    prov.set_capabilities("fake-model", ModelCapabilities(supports_vision=True))
    assert prov.capabilities("fake-model").supports_vision is True


@pytest.mark.asyncio
async def test_ollama_and_openai_compat_with_mock_transport():
    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(
            200,
            json={
                "model": "llama3.1",
                "message": {"role": "assistant", "content": "resposta local"},
                "prompt_eval_count": 15,
                "eval_count": 9,
            },
        )

    ollama_cfg = ProviderConfig(
        name="local",
        type="ollama",
        is_local=True,
        models=[ModelConfig(id="llama3.1")],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(ollama_handler)) as client:
        adapter = OllamaAdapter(ollama_cfg, http_client=client)
        health = await adapter.health_check()
        assert health.ok is True
        resp = await adapter.complete(
            CompletionRequest(model="llama3.1", messages=[Message.text(Role.USER, "oi")])
        )
        assert resp.text() == "resposta local"
        assert resp.usage.confidence == ConfidenceLevel.EXATO

    def compat_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            headers={"x-ratelimit-remaining-requests": "99", "x-ratelimit-limit-requests": "100"},
            json={
                "id": "cmpl-1",
                "model": "compat-1",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok compat"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    compat_cfg = ProviderConfig(
        name="compat",
        type="openai_compat",
        base_url="http://mock.local/v1",
        models=[ModelConfig(id="compat-1")],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(compat_handler)) as client:
        adapter = OpenAICompatAdapter(compat_cfg, http_client=client)
        resp = await adapter.complete(
            CompletionRequest(model="compat-1", messages=[Message.text(Role.USER, "oi")])
        )
        assert resp.text() == "ok compat"
        qi = await adapter.get_quota_info("compat-1")
        assert qi.remaining_requests == 99
        assert qi.confidence == ConfidenceLevel.DA_API

    # create_provider via registro
    built = create_provider(ProviderConfig(name="f", type="fake"))
    assert isinstance(built, FakeProvider)
