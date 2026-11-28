"""Testes adicionais de cobertura do núcleo: estratégias, janelas de cota, EventBus, memória e retomada manual."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from osquestreis.config import QuotaWindowConfig, SchedulerConfig
from osquestreis.defaults import build_demo_config
from osquestreis.events import EventBus
from osquestreis.memory import StateStore
from osquestreis.orchestrator import Orchestrator
from osquestreis.providers.fake import FakeScriptStep, make_fake_provider
from osquestreis.quota import FakeClock, QuotaTracker, compute_window_bounds
from osquestreis.scheduler import CircuitState, ProviderScheduler, register_strategy
from osquestreis.types import (
    CandidateScore,
    CompletionRequest,
    Message,
    Role,
    TaskRequirements,
    TokenUsage,
)


def test_all_window_periods_and_cost_request_limits():
    now = datetime(2026, 12, 15, 14, 30, 0, tzinfo=timezone.utc)
    for period in ("minute", "hour", "day", "week", "month", "custom"):
        start, end = compute_window_bounds(
            QuotaWindowConfig(name=period, period=period, duration_seconds=900), now  # type: ignore[arg-type]
        )
        assert start <= now < end

    clock = FakeClock(now)
    p = make_fake_provider(
        "p_lim",
        quota_windows=[
            QuotaWindowConfig(name="req", period="hour", request_limit=2, cost_limit_usd=1.0),
        ],
    )
    tracker = QuotaTracker(":memory:", providers=[p.config], clock=clock)
    tracker.record_usage("p_lim", "fake-model", TokenUsage(input_tokens=10, output_tokens=10))
    tracker.record_usage("p_lim", "fake-model", TokenUsage(input_tokens=10, output_tokens=10))
    assert tracker.is_exhausted("p_lim") is True
    tracker.close()


@pytest.mark.asyncio
async def test_all_scheduler_strategies_and_custom_strategy():
    p1 = make_fake_provider("p1", tier="A", cost_in=5.0, cost_out=15.0, priority=2, weight=2.0)
    p2 = make_fake_provider("p2", tier="C", cost_in=0.1, cost_out=0.2, priority=1, weight=1.0)
    tracker = QuotaTracker(":memory:", providers=[p1.config, p2.config])

    for strat, expected in [
        ("menor-custo", "p2"),
        ("melhor-qualidade", "p1"),
        ("prioridade-com-fallback", "p2"),
        ("rodizio-ponderado", "p1"),
    ]:
        sched = ProviderScheduler([p1, p2], tracker, config=SchedulerConfig(strategy=strat))  # type: ignore[arg-type]
        assert sched.select(TaskRequirements()).chosen_provider == expected

    sched_fix = ProviderScheduler([p1, p2], tracker, config=SchedulerConfig(strategy="fixo", fixed_provider="p1"))
    assert sched_fix.select(TaskRequirements()).chosen_provider == "p1"

    register_strategy(
        "sempre_ultimo",
        lambda elig, req, s: [CandidateScore(provider=elig[-1][0].name, model=elig[-1][1], score=9.9)],
    )
    sched_custom = ProviderScheduler([p1, p2], tracker)
    assert sched_custom.select(TaskRequirements(strategy_override="sempre_ultimo")).chosen_provider == "p2"

    # AuthError abre circuit breaker imediatamente e faz failover
    p_auth = make_fake_provider("bad_auth", priority=1, script=[FakeScriptStep(error="auth")])
    p_ok = make_fake_provider("ok_prov", priority=2, script=[FakeScriptStep(text="funcionou")])
    t2 = QuotaTracker(":memory:", providers=[p_auth.config, p_ok.config])
    s2 = ProviderScheduler([p_auth, p_ok], t2, config=SchedulerConfig(strategy="prioridade-com-fallback"))
    resp, dec = await s2.execute_with_failover(
        lambda m: CompletionRequest(model=m, messages=[Message.text(Role.USER, "oi")]),
        TaskRequirements(),
    )
    assert resp.text() == "funcionou"
    assert s2.circuit_state("bad_auth") == CircuitState.OPEN
    tracker.close()
    t2.close()


@pytest.mark.asyncio
async def test_event_bus_and_state_store_memory():
    eb = EventBus()
    sync_seen = []
    eb.subscribe_sync(sync_seen.append)
    q = eb.subscribe_async()
    eb.emit("teste", secret="sk-ant-1234567890abcdef")
    ev = await q.get()
    assert ev["secret"] == "[REDIGIDO]"
    assert len(sync_seen) == 1
    assert len(eb.history("teste")) == 1
    eb.unsubscribe_async(q)

    store = StateStore(":memory:")
    store.remember("preferencia", {"idioma": "pt-BR"})
    assert store.recall("preferencia") == {"idioma": "pt-BR"}
    assert store.recall("inexistente", 42) == 42
    store.close()


@pytest.mark.asyncio
async def test_orchestrator_route_and_pipeline_multiprovider(tmp_path):
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".osquestreis")
    orq = Orchestrator.from_model_config(cfg, verbose=False)

    r_route = await orq.arun("Corrigir bug simples", mode="route")
    assert r_route["status"] == "completed"

    r_pipe = await orq.arun("Pesquisar e documentar", mode="pipeline", pipeline=["pesquisador", "redator"])
    assert r_pipe["status"] == "completed"
    assert len(r_pipe["resultados"]) == 2
    if orq.quota_tracker:
        orq.quota_tracker.close()
    orq.state_store.close()
