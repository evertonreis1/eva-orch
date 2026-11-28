"""Testes da Fase 2: QuotaTracker em SQLite, relógio simulado, reserva, alertas e reconciliação."""
from __future__ import annotations

from datetime import datetime, timezone

from osquestreis.config import ModelConfig, ProviderConfig, QuotaWindowConfig
from osquestreis.quota import FakeClock, QuotaTracker
from osquestreis.types import ConfidenceLevel, ModelCapabilities, TokenUsage


def _make_provider(name: str = "p1", limit: int = 1000, reserve: float = 10.0) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        type="fake",
        safety_reserve_pct=reserve,
        models=[
            ModelConfig(
                id="m1",
                capabilities=ModelCapabilities(cost_input_per_1m=2.0, cost_output_per_1m=6.0),
            )
        ],
        quota_windows=[
            QuotaWindowConfig(
                name="horaria",
                period="hour",
                token_limit=limit,
                confidence=ConfidenceLevel.MANUAL,
            )
        ],
    )


def test_quota_tracker_safety_reserve_and_window_reset(tmp_path):
    clock = FakeClock(datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc))
    db = tmp_path / "quota.db"
    alerts_seen = []
    tracker = QuotaTracker(db, providers=[_make_provider("p1", limit=1000, reserve=10.0)], clock=clock, on_alert=alerts_seen.append)

    # Usa 750 tokens (75%) -> dispara alerta de 70%
    tracker.record_usage("p1", "m1", TokenUsage(input_tokens=500, output_tokens=250, confidence=ConfidenceLevel.DA_API))
    assert any(a.threshold_pct == 70 for a in alerts_seen)
    ok, _ = tracker.has_headroom("p1", estimated_tokens=100)
    assert ok is True

    # Reserva de 10% => limite útil é 900. Pedir 200 tokens (750+200=950 > 900) deve ser recusado.
    ok2, reason = tracker.has_headroom("p1", estimated_tokens=200)
    assert ok2 is False
    assert reason is not None

    # Avança o relógio 1 hora -> janela renova automaticamente!
    clock.advance(hours=1)
    ws = tracker.get_provider_windows("p1")[0]
    assert ws.used_tokens == 0
    assert ws.usable_remaining_tokens == 900

    # Persistência: reabrir do SQLite preserva histórico
    tracker.close()
    tracker2 = QuotaTracker(db, providers=[_make_provider("p1", limit=1000, reserve=10.0)], clock=clock)
    assert len(tracker2.get_alerts()) >= 1
    tracker2.close()


def test_quota_reconciliation_records_deviation():
    clock = FakeClock(datetime(2026, 11, 28, 14, 15, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(":memory:", providers=[_make_provider("p1", limit=10000)], clock=clock)
    tracker.record_usage("p1", "m1", TokenUsage(input_tokens=400, output_tokens=100, confidence=ConfidenceLevel.ESTIMADO))

    rec = tracker.reconcile(
        "p1",
        "horaria",
        authoritative_used_tokens=620,
        source="api-usage-endpoint",
        confidence=ConfidenceLevel.DA_API,
    )
    assert rec is not None
    assert rec.local_tokens == 500
    assert rec.authoritative_tokens == 620
    assert rec.deviation_tokens == 120
    assert rec.confidence == ConfidenceLevel.DA_API

    ws = tracker.get_provider_windows("p1")[0]
    assert ws.used_tokens == 620
    assert ws.confidence == ConfidenceLevel.DA_API
    assert len(tracker.get_reconciliations("p1")) == 1
    tracker.close()


def test_burn_down_projection():
    clock = FakeClock(datetime(2026, 11, 28, 14, 0, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(":memory:", providers=[_make_provider("p1", limit=1000)], clock=clock)
    clock.advance(minutes=15)  # 25% da janela
    tracker.record_usage("p1", "m1", TokenUsage(input_tokens=400, output_tokens=100))  # 50% usado em 25% do tempo
    ws = tracker.get_provider_windows("p1")[0]
    assert ws.burn_rate_ratio > 1.5
    assert "esgota em" in ws.projection
    tracker.close()
