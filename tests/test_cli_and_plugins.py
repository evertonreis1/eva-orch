"""Testes da Fase 8: CLI completa (init, providers, quota, agents, plan, run, runs, report) e plugins."""
from __future__ import annotations

import json

from osquestreis.cli import main
from osquestreis.plugins import PluginManager


def test_cli_full_offline_demo_flow(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    # 1) init --demo
    assert main(["init", "--demo"]) == 0
    assert (tmp_path / "osquestreis.json").exists()
    assert (tmp_path / "workspace").is_dir()

    # 2) providers status & test
    assert main(["providers", "status"]) == 0
    out = capsys.readouterr().out
    assert "anthropic" in out and "gemini" in out

    assert main(["providers", "test"]) == 0
    assert "OK" in capsys.readouterr().out

    # 3) quota show & set
    assert main(["quota", "set", "--provider", "openai", "--window", "horaria", "--tokens", "450000"]) == 0
    assert "450000" in capsys.readouterr().out

    # 4) agents
    assert main(["agents"]) == 0
    ag_out = capsys.readouterr().out
    for name in ("pesquisador", "arquiteto", "programador", "testador", "revisor", "redator", "analista"):
        assert name in ag_out

    # 5) plan
    assert main(["plan", "Criar utilitário"]) == 0
    plan_json = json.loads(capsys.readouterr().out)
    assert "plano" in plan_json and "simulacao" in plan_json

    # 6) run --dry-run e run real
    assert main(["run", "Criar utilitário", "--dry-run"]) == 0
    assert "modo sombra" in capsys.readouterr().out

    assert main(["run", "Criar utilitário", "--quiet"]) == 0
    assert "Entrega consolidada" in capsys.readouterr().out

    # 7) runs & report
    assert main(["runs"]) == 0
    runs_out = capsys.readouterr().out.strip()
    run_id = runs_out.split()[0]
    rep_file = tmp_path / "relatorio.md"
    assert main(["report", run_id, "--format", "md", "--out", str(rep_file)]) == 0
    assert rep_file.exists()
    assert "Relatório de Execução" in rep_file.read_text(encoding="utf-8")


def test_plugin_manager_hooks():
    pm = PluginManager()
    seen = []
    pm.register_hook("on_run_start", lambda payload: seen.append(payload["goal"]))
    pm.dispatch("on_run_start", {"goal": "teste"})
    assert seen == ["teste"]
