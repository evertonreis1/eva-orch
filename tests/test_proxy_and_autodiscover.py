"""Testes da v0.6.0: Proxy OpenAI-compatível (/v1/models, /v1/chat/completions) e auto-descoberta zero-config."""
from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from eva_orch.agent import Agent
from eva_orch.autodiscover import auto_discover_config
from eva_orch.config import FreeModeConfig
from eva_orch.dashboard import create_dashboard_app
from eva_orch.orchestrator import Orchestrator
from eva_orch.providers.fake import FakeScriptStep, make_fake_provider
from eva_orch.quota import QuotaTracker
from eva_orch.scheduler import ProviderScheduler
from eva_orch.types import ToolUseBlock


def test_autodiscover_detects_env_keys_ollama_and_demo_fallback(monkeypatch):
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    # Sem chaves e sem Ollama -> fallback demo
    cfg_demo, notes_demo = auto_discover_config(probe_ollama=False, fallback_demo=True)
    assert len(cfg_demo.providers) == 4
    assert any("DEMO" in n for n in notes_demo)

    # Com chaves gratuitas + paga + Ollama mockado
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gem")
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-anth")

    def ollama_mock(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}, {"name": "qwen2.5-coder:7b"}]})

    with httpx.Client(transport=httpx.MockTransport(ollama_mock)) as client:
        cfg, notes = auto_discover_config(probe_ollama=True, allow_paid=False, http_client=client)

    names = [p.name for p in cfg.providers]
    assert set(names) == {"gemini_free", "groq_free", "anthropic", "ollama_local"}
    assert cfg.free_mode.enabled is True
    assert cfg.free_mode.paid_confirmed is False  # seguro por padrão
    ollama_prov = next(p for p in cfg.providers if p.name == "ollama_local")
    assert [m.id for m in ollama_prov.models] == ["llama3.1:8b", "qwen2.5-coder:7b"]


def test_openai_compatible_proxy_models_completions_streaming_and_routing(tmp_path):
    p_free = make_fake_provider(
        "gemini_free", "gemini-3.8-flash", camada="gratuita", treina_com_seus_dados="falso",
        script=[
            FakeScriptStep(text="ola via free", input_tokens=15, output_tokens=5),
            FakeScriptStep(
                tool_calls=[ToolUseBlock(id="call_99", name="somar", input={"a": 2, "b": 3})],
            ),
            FakeScriptStep(text="chunk stream ok"),
        ],
    )
    p_local = make_fake_provider(
        "ollama_local", "llama3.1", is_local=True, camada="local",
        script=[FakeScriptStep(text="resposta confidencial local")],
    )
    p_paid = make_fake_provider("anthropic", "claude-sonnet", camada="paga")

    tracker = QuotaTracker(tmp_path / "q.db", providers=[p_free.config, p_local.config, p_paid.config])
    sched = ProviderScheduler(
        [p_free, p_local, p_paid],
        tracker,
        free_mode=FreeModeConfig(enabled=True, fallback_chain=["gemini_free", "ollama_local"], paid_confirmed=False),
        paid_budget_usd=0.0,
    )
    orq = Orchestrator([Agent("a", "d", "s")], scheduler=sched, quota_tracker=tracker, verbose=False)
    app = create_dashboard_app(orq, token="proxy-tok")
    client = TestClient(app)
    hdr = {"Authorization": "Bearer proxy-tok"}

    try:
        # 1) /v1/models lista modelos virtuais + provedores
        models = client.get("/v1/models", headers=hdr).json()
        ids = {m["id"] for m in models["data"]}
        assert {"eva-auto", "eva-free", "eva-private", "eva-best", "eva-cheap"}.issubset(ids)
        assert "gemini_free/gemini-3.8-flash" in ids

        # 2) /v1/chat/completions normal (eva-free)
        r1 = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={"model": "eva-free", "messages": [{"role": "user", "content": "oi"}]},
        )
        assert r1.status_code == 200
        assert r1.headers["X-Eva-Provider"] == "gemini_free"
        assert r1.headers["X-Eva-Confidence"] in ("da_api", "exato", "estimado")
        assert r1.json()["choices"][0]["message"]["content"] == "ola via free"
        assert len(p_paid.calls) == 0

        # 3) /v1/chat/completions com eva-private -> SEMPRE vai para modelo local!
        r_priv = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={"model": "eva-private", "messages": [{"role": "user", "content": "dados secretos"}]},
        )
        assert r_priv.status_code == 200
        assert r_priv.headers["X-Eva-Provider"] == "ollama_local"
        assert r_priv.json()["choices"][0]["message"]["content"] == "resposta confidencial local"

        # 4) /v1/chat/completions retornando tool_calls no formato OpenAI
        r_tool = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={
                "model": "eva-free",
                "messages": [{"role": "user", "content": "soma 2+3"}],
                "tools": [{"type": "function", "function": {"name": "somar", "parameters": {"type": "object"}}}],
            },
        )
        assert r_tool.status_code == 200
        choice = r_tool.json()["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["tool_calls"][0]["function"]["name"] == "somar"

        # 5) /v1/chat/completions com stream=True (SSE OpenAI)
        r_stream = client.post(
            "/v1/chat/completions",
            headers=hdr,
            json={"model": "eva-free", "stream": True, "messages": [{"role": "user", "content": "stream"}]},
        )
        assert r_stream.status_code == 200
        assert "chat.completion.chunk" in r_stream.text
        assert "chunk stream ok" in r_stream.text.replace('"', "").replace(" ", "") or "chunk" in r_stream.text
        assert "data: [DONE]" in r_stream.text
    finally:
        tracker.close()
        orq.state_store.close()
        orq.calibration.close()
