"""Testes da Fase 3: estratégias, use-it-or-lose-it, burn-down, circuit breaker, tiers, políticas e dry-run."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from osquestreis.config import QuotaWindowConfig, SchedulerConfig, TimeRotationSlot
from osquestreis.errors import QualityDegradationError
from osquestreis.providers.fake import FakeScriptStep, make_fake_provider
from osquestreis.quota import FakeClock, QuotaTracker
from osquestreis.scheduler import CircuitState, ProviderScheduler
from osquestreis.types import (
    CompletionRequest,
    ConfidenceLevel,
    DataSensitivity,
    Message,
    QualityTier,
    Role,
    TaskRequirements,
    TokenUsage,
)


async def _instant_sleep(_: float) -> None:
    return None


def test_use_it_or_lose_it_prioritizes_expiring_quota():
    # Relógio às 14:45 -> janela horária expira em 15 min; janela diária expira em 9h15
    clock = FakeClock(datetime(2026, 11, 28, 14, 45, 0, tzinfo=timezone.utc))
    p_expiring = make_fake_provider(
        "expira_logo",
        quota_windows=[QuotaWindowConfig(name="horaria", period="hour", token_limit=10_000, confidence=ConfidenceLevel.MANUAL)],
    )
    p_long = make_fake_provider(
        "expira_tarde",
        quota_windows=[QuotaWindowConfig(name="diaria", period="day", token_limit=10_000, confidence=ConfidenceLevel.MANUAL)],
    )
    tracker = QuotaTracker(":memory:", providers=[p_expiring.config, p_long.config], clock=clock)
    sched = ProviderScheduler([p_expiring, p_long], tracker, clock=clock, sleep_fn=_instant_sleep)

    dec = sched.select(TaskRequirements(estimated_tokens=500))
    assert dec.chosen_provider == "expira_logo"
    tracker.close()


def test_burn_down_brakes_fast_burner():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc))
    p_fast = make_fake_provider(
        "queimando_rapido",
        quota_windows=[QuotaWindowConfig(name="horaria", period="hour", token_limit=10_000)],
    )
    p_slow = make_fake_provider(
        "tranquilo",
        quota_windows=[QuotaWindowConfig(name="horaria", period="hour", token_limit=10_000)],
    )
    tracker = QuotaTracker(":memory:", providers=[p_fast.config, p_slow.config], clock=clock)
    clock.advance(minutes=15)  # 25% da hora
    # p_fast já queimou 75% da cota; p_slow queimou apenas 10%
    tracker.record_usage("queimando_rapido", "fake-model", TokenUsage(input_tokens=5000, output_tokens=2500))
    tracker.record_usage("tranquilo", "fake-model", TokenUsage(input_tokens=600, output_tokens=400))

    sched = ProviderScheduler([p_fast, p_slow], tracker, clock=clock, sleep_fn=_instant_sleep)
    dec = sched.select(TaskRequirements(estimated_tokens=500))
    assert dec.chosen_provider == "tranquilo"
    tracker.close()


def test_time_rotation_switches_providers_on_clock_advance():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc))
    p1 = make_fake_provider("gemini")
    p2 = make_fake_provider("openai")
    tracker = QuotaTracker(":memory:", providers=[p1.config, p2.config], clock=clock)
    cfg = SchedulerConfig(
        strategy="rodizio-por-tempo",
        time_rotation=[
            TimeRotationSlot(provider="gemini", duration_minutes=60),
            TimeRotationSlot(provider="openai", duration_minutes=60),
        ],
    )
    sched = ProviderScheduler([p1, p2], tracker, config=cfg, clock=clock, sleep_fn=_instant_sleep)

    assert sched.select(TaskRequirements()).chosen_provider == "gemini"
    clock.advance(minutes=65)
    assert sched.select(TaskRequirements()).chosen_provider == "openai"
    tracker.close()


def test_confidential_policy_never_uses_external_provider():
    p_ext = make_fake_provider("nuvem", is_local=False)
    p_loc = make_fake_provider("ollama_local", is_local=True)
    tracker = QuotaTracker(":memory:", providers=[p_ext.config, p_loc.config])
    sched = ProviderScheduler([p_ext, p_loc], tracker, sleep_fn=_instant_sleep)

    dec = sched.select(TaskRequirements(data_sensitivity=DataSensitivity.CONFIDENCIAL))
    assert dec.chosen_provider == "ollama_local"
    ext_cand = next(c for c in dec.candidates if c.provider == "nuvem")
    assert ext_cand.eligible is False
    tracker.close()


def test_min_tier_prevents_silent_degradation():
    p_low = make_fake_provider("barato", tier="C")
    tracker = QuotaTracker(":memory:", providers=[p_low.config])
    sched = ProviderScheduler([p_low], tracker, config=SchedulerConfig(allow_quality_degradation=False))

    with pytest.raises(QualityDegradationError):
        sched.select(TaskRequirements(min_tier=QualityTier.A))

    sched.config.allow_quality_degradation = True
    dec = sched.select(TaskRequirements(min_tier=QualityTier.A))
    assert dec.chosen_provider == "barato"
    assert dec.degraded is True
    tracker.close()


@pytest.mark.asyncio
async def test_failover_and_circuit_breaker_open_and_recover():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc))
    p_bad = make_fake_provider(
        "instavel",
        priority=1,
        script=[
            FakeScriptStep(error="overloaded"),
            FakeScriptStep(error="overloaded"),
            FakeScriptStep(text="voltei!"),
        ],
    )
    p_good = make_fake_provider("estavel", priority=2, script=[FakeScriptStep(text="ok backup")])
    tracker = QuotaTracker(":memory:", providers=[p_bad.config, p_good.config], clock=clock)
    cfg = SchedulerConfig(
        strategy="prioridade-com-fallback",
        circuit_breaker_failures=2,
        circuit_breaker_recovery_seconds=30.0,
        max_retries_per_provider=1,
    )
    sched = ProviderScheduler([p_bad, p_good], tracker, config=cfg, clock=clock, sleep_fn=_instant_sleep)

    resp, dec = await sched.execute_with_failover(
        lambda m: CompletionRequest(model=m, messages=[Message.text(Role.USER, "oi")]),
        TaskRequirements(),
    )
    assert resp.text() == "ok backup"
    assert dec.chosen_provider == "estavel"
    assert sched.circuit_state("instavel") == CircuitState.OPEN

    # Avança o relógio além do tempo de recuperação -> meio-aberto -> sucesso fecha novamente!
    clock.advance(seconds=35)
    assert sched.circuit_state("instavel") == CircuitState.HALF_OPEN
    resp2, dec2 = await sched.execute_with_failover(
        lambda m: CompletionRequest(model=m, messages=[Message.text(Role.USER, "oi2")]),
        TaskRequirements(),
    )
    assert resp2.text() == "voltei!"
    assert dec2.chosen_provider == "instavel"
    assert sched.circuit_state("instavel") == CircuitState.CLOSED
    tracker.close()


def test_dry_run_plan_simulates_without_calling_api():
    p1 = make_fake_provider(
        "p1",
        quota_windows=[QuotaWindowConfig(name="d", period="day", token_limit=1000)],
    )
    tracker = QuotaTracker(":memory:", providers=[p1.config])
    sched = ProviderScheduler([p1], tracker)

    sim = sched.dry_run_plan([("s1", TaskRequirements(estimated_tokens=500)), ("s2", TaskRequirements(estimated_tokens=600))])
    assert sim["fits_quota"] is False
    assert len(p1.calls) == 0  # nenhuma chamada de API!
    assert sim["by_provider"]["p1"]["tokens"] == 1100
    tracker.close()
