"""Testes da v0.5.0: calibração empírica viva, detecção de drift silencioso e testes canário em sombra."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from eva_orch.calibration import CalibrationEngine
from eva_orch.cli import main
from eva_orch.dashboard import create_dashboard_app
from eva_orch.defaults import build_demo_config
from eva_orch.events import EventBus
from eva_orch.orchestrator import Orchestrator
from eva_orch.providers.fake import make_fake_provider
from eva_orch.quota import QuotaTracker
from eva_orch.scheduler import ProviderScheduler
from eva_orch.types import TaskRequirements


def test_empirical_calibration_closes_loop_into_scheduler():
    """O agendador promove automaticamente o modelo que aprova em 1ª passada com menos retrabalho."""
    p_a = make_fake_provider("prov_a", "m_a", tier="A", cost_in=1.0, cost_out=3.0)
    p_b = make_fake_provider("prov_b", "m_b", tier="A", cost_in=1.0, cost_out=3.0)
    cal = CalibrationEngine(":memory:")

    # prov_a sofre retrabalho constante (3x tokens e nota baixa); prov_b aprova em 1ª passada com nota 9.5
    for _ in range(4):
        cal.record_outcome(
            "prov_a", "m_a", "programador",
            approved_first_pass=False, review_score=4.5, first_attempt_tokens=500, total_tokens=1500,
        )
        cal.record_outcome(
            "prov_b", "m_b", "programador",
            approved_first_pass=True, review_score=9.5, first_attempt_tokens=500, total_tokens=500,
        )

    tracker = QuotaTracker(":memory:", providers=[p_a.config, p_b.config])
    sched = ProviderScheduler([p_a, p_b], tracker, calibration_engine=cal)
    dec = sched.select(TaskRequirements(agent_name="programador"))

    assert dec.chosen_provider == "prov_b"
    assert dec.candidates[0].breakdown["empirical_quality"] > dec.candidates[1].breakdown["empirical_quality"]
    cal.close()
    tracker.close()


def test_silent_model_drift_detection_emits_alert():
    bus = EventBus()
    cal = CalibrationEngine(":memory:", event_bus=bus)

    # Linha de base saudável (nota 9.2, 100% 1ª passada)
    for _ in range(4):
        assert cal.record_outcome("prov_x", "m1", "arquiteto", approved_first_pass=True, review_score=9.2) is None

    # Queda silenciosa recente (nota 5.5, falhando em 1ª passada)
    cal.record_outcome("prov_x", "m1", "arquiteto", approved_first_pass=False, review_score=5.5)
    cal.record_outcome("prov_x", "m1", "arquiteto", approved_first_pass=False, review_score=5.0)
    drift = cal.record_outcome("prov_x", "m1", "arquiteto", approved_first_pass=False, review_score=5.2)

    assert drift is not None
    assert "Degradação detectada" in drift
    assert len(bus.history("model_drift_detected")) >= 1
    board = cal.leaderboard()
    assert board[0].drift_detected is True
    cal.close()


@pytest.mark.asyncio
async def test_shadow_canary_produces_promote_and_keep_recommendations():
    cal = CalibrationEngine(":memory:")

    # Candidato gratuito mantém ~97% da qualidade do primário caro -> PROMOVER
    for _ in range(2):
        rec = await cal.run_shadow_canary(
            agent="redator",
            primary_provider="anthropic",
            primary_model="claude-sonnet",
            primary_output="texto otimo",
            primary_cost_usd=0.05,
            candidate_provider="gemini_free",
            candidate_model="gemini-2.5-flash",
            run_candidate_fn=lambda: _async_pair("texto otimo tambem", 0.0),
            score_fn=lambda txt: _async_val(9.0 if "otimo" in txt else 5.0),
        )
    assert rec.verdict == "PROMOVER"
    assert rec.estimated_savings_pct == 100.0

    # Candidato fraco cai muito na nota -> MANTER_PRIMARIO
    for _ in range(2):
        rec_weak = await cal.run_shadow_canary(
            agent="arquiteto",
            primary_provider="anthropic",
            primary_model="claude-sonnet",
            primary_output="arquitetura solida",
            primary_cost_usd=0.08,
            candidate_provider="ollama_local",
            candidate_model="tiny-model",
            run_candidate_fn=lambda: _async_pair("rascunho incompleto", 0.0),
            score_fn=lambda txt: _async_val(9.2 if "solida" in txt else 5.5),
        )
    assert rec_weak.verdict == "MANTER_PRIMARIO"
    cal.close()


async def _async_pair(a: str, b: float) -> tuple[str, float]:
    return a, b


async def _async_val(v: float) -> float:
    return v


def test_calibration_dashboard_endpoint_and_cli(tmp_path, capsys):
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".eva-orch")
    orq = Orchestrator.from_model_config(cfg, verbose=False)
    orq.calibration.record_outcome("gemini", "gemini-2.5-flash", "programador", approved_first_pass=True, review_score=9.0)

    app = create_dashboard_app(orq, token="tok")
    client = TestClient(app)
    res = client.get("/api/calibration", headers={"Authorization": "Bearer tok"}).json()
    assert len(res["leaderboard"]) == 1
    assert "Calibração & Canário" in client.get("/").text

    assert main(["calibrate", "--demo"]) == 0
    assert "PROVEDOR/MODELO" in capsys.readouterr().out
    if orq.quota_tracker:
        orq.quota_tracker.close()
    orq.state_store.close()
    orq.calibration.close()
