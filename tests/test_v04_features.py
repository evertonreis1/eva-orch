"""Testes da v0.4.0: streaming SSE de tokens, reconciliação via API de usage e cliente MCP."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from eva_orch.agent import Agent
from eva_orch.config import MCPServerConfig, ProviderConfig, QuotaWindowConfig, SchedulerConfig
from eva_orch.dashboard import create_dashboard_app
from eva_orch.defaults import build_demo_config
from eva_orch.events import EventBus
from eva_orch.mcp_client import MCPClient
from eva_orch.orchestrator import Orchestrator
from eva_orch.providers.fake import FakeScriptStep, make_fake_provider
from eva_orch.quota import QuotaTracker, UsageReconciler
from eva_orch.scheduler import ProviderScheduler
from eva_orch.types import ConfidenceLevel, TokenUsage, ToolUseBlock


@pytest.mark.asyncio
async def test_realtime_token_streaming_emits_deltas_and_supports_failover():
    p_fail = make_fake_provider("p_fail", priority=1, script=[FakeScriptStep(error="quota_exhausted")])
    p_ok = make_fake_provider("p_ok", priority=2, script=[FakeScriptStep(text="ola mundo streaming")])

    tracker = QuotaTracker(":memory:", providers=[p_fail.config, p_ok.config])
    sched = ProviderScheduler([p_fail, p_ok], tracker, config=SchedulerConfig(strategy="prioridade-com-fallback"))
    bus = EventBus()
    deltas: list[str] = []
    bus.subscribe_sync(lambda ev: deltas.append(ev["delta"]) if ev["type"] == "token_delta" else None)

    ag = Agent("redator", "escreve", "Voce escreve.")
    res = await ag.arun(sched, "Diga ola", event_bus=bus)

    assert res.output == "ola mundo streaming"
    assert res.providers_used == ["p_ok"]
    assert "".join(deltas) == "ola mundo streaming"
    assert len(deltas) >= 2  # emitido em múltiplos chunks
    tracker.close()


@pytest.mark.asyncio
async def test_usage_reconciler_http_and_dashboard_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_BILLING_KEY", "sk-test-billing-123456")

    def handler(request: httpx.Request) -> httpx.Response:
        if "forbidden" in str(request.url):
            return httpx.Response(403, json={"error": "forbidden"})
        return httpx.Response(200, json={"data": [{"results": [{"input_tokens": 700, "output_tokens": 300}]}]})

    p_ok = ProviderConfig(
        name="openai_org",
        type="openai",
        api_key_env="TEST_BILLING_KEY",
        usage_endpoint="https://api.mock.local/v1/usage",
        quota_windows=[QuotaWindowConfig(name="diaria", period="day", token_limit=10_000)],
    )
    p_403 = ProviderConfig(
        name="no_perm",
        type="openai",
        api_key_env="TEST_BILLING_KEY",
        usage_endpoint="https://api.mock.local/v1/forbidden",
        quota_windows=[QuotaWindowConfig(name="diaria", period="day", token_limit=10_000)],
    )
    tracker = QuotaTracker(":memory:", providers=[p_ok, p_403])
    tracker.record_usage("openai_org", "m", TokenUsage(input_tokens=400, output_tokens=100, confidence=ConfidenceLevel.ESTIMADO))
    bus = EventBus()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        reconciler = UsageReconciler(tracker, [p_ok, p_403], event_bus=bus, http_client=http_client)
        recs = await reconciler.reconcile_once()

    assert len(recs) == 1
    assert recs[0].provider == "openai_org"
    assert recs[0].authoritative_tokens == 1000
    assert recs[0].deviation_tokens == 500
    assert recs[0].confidence == ConfidenceLevel.DA_API
    assert len(bus.history("quota_reconciled")) == 1
    tracker.close()

    # Endpoint do painel /api/quota/reconcile
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".eva-orch")
    orq = Orchestrator.from_model_config(cfg, verbose=False)
    app = create_dashboard_app(orq, token="tok")
    client = TestClient(app)
    resp = client.post("/api/quota/reconcile", headers={"Authorization": "Bearer tok"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert "Saída em Tempo Real (Stream SSE)" in client.get("/").text
    if orq.quota_tracker:
        orq.quota_tracker.close()
    orq.state_store.close()


@pytest.mark.asyncio
async def test_mcp_client_discovers_and_invokes_tool_inside_agent():
    def mcp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "buscar_doc",
                                "description": "Busca na base de docs",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"query": {"type": "string"}},
                                    "required": ["query"],
                                },
                            }
                        ]
                    },
                },
            )
        if body["method"] == "tools/call":
            q = body["params"]["arguments"]["query"]
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": f"Doc encontrado para: {q}"}]},
                },
            )
        return httpx.Response(400)

    mcp_cfg = MCPServerConfig(name="docs", transport="http", url="http://mcp.mock.local/rpc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(mcp_handler)) as http_client:
        mcp = MCPClient(mcp_cfg, http_client=http_client)
        tools = await mcp.discover_tools()
        assert "mcp:docs:buscar_doc" in tools

        p = make_fake_provider(
            "p1",
            script=[
                FakeScriptStep(
                    tool_calls=[ToolUseBlock(id="c1", name="mcp:docs:buscar_doc", input={"query": "cotas"})]
                ),
                FakeScriptStep(text="Resposta baseada no MCP."),
            ],
        )
        tracker = QuotaTracker(":memory:", providers=[p.config])
        sched = ProviderScheduler([p], tracker)
        ag = Agent("pesq", "pesquisa", "Use MCP.", tools=[tools["mcp:docs:buscar_doc"]])
        res = await ag.arun(sched, "Busque sobre cotas")
        assert res.output == "Resposta baseada no MCP."
        # Verifica que o resultado do MCP chegou no histórico da 2ª chamada
        assert "Doc encontrado para: cotas" in p.calls[1].messages[2].content[0].content
        tracker.close()
