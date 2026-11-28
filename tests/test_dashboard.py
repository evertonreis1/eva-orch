"""Testes da Fase 7: API HTTP do painel, autenticação por token, ações operacionais, relatórios e smoke do frontend."""
from __future__ import annotations

from fastapi.testclient import TestClient

from eva_orch.dashboard import create_dashboard_app
from eva_orch.defaults import build_demo_config
from eva_orch.orchestrator import Orchestrator


def _make_client(tmp_path):
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".eva-orch")
    orq = Orchestrator.from_model_config(cfg, verbose=False)
    app = create_dashboard_app(orq, token="tok-teste-123")
    return TestClient(app), orq


def test_dashboard_auth_and_static_smoke(tmp_path):
    client, orq = _make_client(tmp_path)
    try:
        # Sem token -> 401
        assert client.get("/api/overview").status_code == 401
        # Health público -> 200
        assert client.get("/api/health").json()["ok"] is True

        # Frontend HTML + static JS/CSS carregam
        html = client.get("/")
        assert html.status_code == 200
        assert "eva-orch" in html.text
        assert 'window.__EVA_ORCH_TOKEN__ = "tok-teste-123"' in html.text
        assert "Linha do Tempo" in html.text
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/styles.css").status_code == 200

        # Com token -> 200 e todos os números têm selo de confiança
        hdr = {"Authorization": "Bearer tok-teste-123"}
        ov = client.get("/api/overview", headers=hdr).json()
        assert len(ov["providers"]) == 4
        for p in ov["providers"]:
            for w in p["windows"]:
                assert w["confidence"] in ("exato", "da_api", "estimado", "manual")
    finally:
        if orq.quota_tracker:
            orq.quota_tracker.close()
        orq.state_store.close()


def test_dashboard_provider_controls_runs_config_and_reports(tmp_path):
    client, orq = _make_client(tmp_path)
    hdr = {"Authorization": "Bearer tok-teste-123"}
    try:
        # Pausar, retomar, forçar, editar cota, testar conexão
        assert client.post("/api/providers/openai/pause", headers=hdr).json()["paused"] is True
        ov = client.get("/api/overview", headers=hdr).json()
        oai = next(p for p in ov["providers"] if p["name"] == "openai")
        assert oai["state"] == "pausado"

        assert client.post("/api/providers/openai/resume", headers=hdr).json()["paused"] is False
        assert client.post("/api/providers/gemini/force", headers=hdr).json()["forced_provider"] == "gemini"
        assert client.post("/api/providers/none/force", headers=hdr).json()["forced_provider"] is None

        assert client.post(
            "/api/providers/openai/quota",
            headers=hdr,
            json={"window_name": "horaria", "token_limit": 333000},
        ).status_code == 200

        test_res = client.post("/api/providers/gemini/test", headers=hdr).json()
        assert test_res["ok"] is True

        # Preview e update de configuração
        prev = client.post("/api/config/preview", headers=hdr, json={"strategy": "menor-custo"}).json()
        assert prev["valid"] is True
        assert client.post("/api/config", headers=hdr, json={"strategy": "menor-custo"}).json()["strategy"] == "menor-custo"

        # Disparar execução demo e exportar relatório MD e HTML
        run_res = client.post(
            "/api/runs",
            headers=hdr,
            json={"objetivo": "Criar utilitário", "mode": "plan", "dry_run": False},
        ).json()
        run_id = run_res["run_id"]
        assert run_res["status"] == "completed"

        md = client.get(f"/api/runs/{run_id}/report?fmt=md", headers=hdr)
        assert md.status_code == 200
        assert "Relatório de Execução" in md.text

        html_rep = client.get(f"/api/runs/{run_id}/report?fmt=html", headers=hdr)
        assert html_rep.status_code == 200
        assert "<html" in html_rep.text
    finally:
        if orq.quota_tracker:
            orq.quota_tracker.close()
        orq.state_store.close()
