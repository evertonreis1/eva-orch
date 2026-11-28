"""Interface de linha de comando completa do eva-orch."""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import threading
from pathlib import Path
from typing import List, Optional

from .autodiscover import auto_discover_config
from .config import EvaOrchConfig
from .dashboard import create_dashboard_app
from .defaults import build_demo_config, build_free_profile_config
from .errors import EvaOrchError
from .orchestrator import Orchestrator
from .reports import render_report_html, render_report_markdown
from .types import ConfidenceLevel


def _load_orchestrator(
    config_path: str,
    *,
    demo: bool = False,
    strategy: Optional[str] = None,
    approve_mode: Optional[str] = None,
    budget_usd: Optional[float] = None,
    verbose: bool = True,
) -> Orchestrator:
    if demo or not Path(config_path).exists() and demo:
        cfg = build_demo_config()
    else:
        cfg = EvaOrchConfig.from_file(config_path)
    if strategy:
        cfg.scheduler.strategy = strategy  # type: ignore[assignment]
    if approve_mode:
        cfg.policies.approve_mode = approve_mode  # type: ignore[assignment]
    if budget_usd is not None:
        cfg.budget.max_cost_usd = budget_usd
    return Orchestrator.from_model_config(cfg, verbose=verbose)


def _interactive_approval(tool_name: str, args: dict) -> bool:
    print(f"[aprovação] Agente quer executar '{tool_name}' com args={str(args)[:120]}. Permitir? [s/N] ", end="")
    try:
        ans = input().strip().lower()
    except EOFError:
        return False
    return ans in ("s", "sim", "y", "yes")


def _print_providers_table(orq: Orchestrator) -> None:
    assert orq.scheduler is not None and orq.quota_tracker is not None
    print(f"{'PROVEDOR':<16} {'TIPO':<13} {'ESTADO':<13} {'JANELA':<10} {'USO':<18} {'CONFIANÇA':<10} {'CB':<10}")
    print("-" * 96)
    for name, prov in orq.scheduler.providers.items():
        windows = orq.quota_tracker.get_provider_windows(name)
        w = windows[0] if windows else None
        uso = f"{w.used_tokens}/{w.limit_tokens or '∞'} ({w.used_pct:.0f}%)" if w else "-"
        conf = w.confidence.value if w else "estimado"
        estado = "pausado" if orq.scheduler.is_paused(name) else ("esgotado" if orq.quota_tracker.is_exhausted(name) else "saudavel")
        cb = orq.scheduler.circuit_state(name).value
        print(f"{name:<16} {prov.provider_type:<13} {estado:<13} {(w.window_name if w else '-'):<10} {uso:<18} {conf:<10} {cb:<10}")


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="eva-orch", description="Orquestrador multi-provedor de agentes de IA")
    sub = p.add_subparsers(dest="cmd", required=True)

    # init
    s_init = sub.add_parser("init", help="cria eva-orch.json e workspace/ no diretório atual")
    s_init.add_argument("--demo", action="store_true", help="cria configuração offline com provedores falsos (sem chaves)")
    s_init.add_argument("--free", action="store_true", help="cria perfil pessoal gratuito (3 provedores gratuitos + 1 local)")
    s_init.add_argument("--force", action="store_true", help="sobrescreve eva-orch.json existente")

    # providers
    s_prov = sub.add_parser("providers", help="lista, testa ou mostra status dos provedores")
    s_prov.add_argument("action", choices=["list", "status", "test"], nargs="?", default="status")
    s_prov.add_argument("--config", default="eva-orch.json")
    s_prov.add_argument("--demo", action="store_true")

    # quota
    s_quota = sub.add_parser("quota", help="visualiza ou edita cotas configuradas")
    s_quota.add_argument("action", choices=["show", "set"], nargs="?", default="show")
    s_quota.add_argument("--config", default="eva-orch.json")
    s_quota.add_argument("--demo", action="store_true")
    s_quota.add_argument("--provider")
    s_quota.add_argument("--window", default="diaria")
    s_quota.add_argument("--tokens", type=int)

    # agents
    s_ag = sub.add_parser("agents", help="lista os agentes configurados")
    s_ag.add_argument("--config", default="eva-orch.json")
    s_ag.add_argument("--demo", action="store_true")

    # plan
    s_plan = sub.add_parser("plan", help="gera o plano (DAG) e simula o consumo nas cotas")
    s_plan.add_argument("objetivo")
    s_plan.add_argument("--config", default="eva-orch.json")
    s_plan.add_argument("--demo", action="store_true")
    s_plan.add_argument("--strategy")

    # run
    s_run = sub.add_parser("run", help="executa um objetivo")
    s_run.add_argument("objetivo")
    s_run.add_argument("--config", default="eva-orch.json")
    s_run.add_argument("--mode", choices=["plan", "route", "pipeline"], default="plan")
    s_run.add_argument("--pipeline", help="agentes separados por vírgula (modo pipeline)")
    s_run.add_argument("--strategy")
    s_run.add_argument("--free-only", action="store_true", help="força estratégia somente-gratuito (custo zero)")
    s_run.add_argument("--budget", type=float, help="limite máximo de custo em USD")
    s_run.add_argument("--approve-mode", choices=["auto", "confirmar-acoes-perigosas", "confirmar-tudo"])
    s_run.add_argument("--dry-run", action="store_true")
    s_run.add_argument("--auto-resume", action="store_true")
    s_run.add_argument("--dashboard", action="store_true", help="sobe o painel web junto com a execução")
    s_run.add_argument("--demo", action="store_true", help="usa provedores falsos offline (sem chaves)")
    s_run.add_argument("--model")
    s_run.add_argument("--quiet", action="store_true")

    # resume
    s_res = sub.add_parser("resume", help="retoma uma execução pausada a partir do checkpoint")
    s_res.add_argument("run_id")
    s_res.add_argument("--config", default="eva-orch.json")
    s_res.add_argument("--demo", action="store_true")
    s_res.add_argument("--auto-resume", action="store_true")

    # runs
    s_runs = sub.add_parser("runs", help="lista execuções salvas")
    s_runs.add_argument("--config", default="eva-orch.json")
    s_runs.add_argument("--demo", action="store_true")

    # report
    s_rep = sub.add_parser("report", help="exporta relatório de uma execução em Markdown ou HTML")
    s_rep.add_argument("run_id")
    s_rep.add_argument("--format", choices=["md", "html"], default="md")
    s_rep.add_argument("--out", help="arquivo de saída opcional")
    s_rep.add_argument("--config", default="eva-orch.json")
    s_rep.add_argument("--demo", action="store_true")

    # calibrate
    s_cal = sub.add_parser("calibrate", help="exibe ranking empírico de qualidade/retrabalho, drift e recomendações canário")
    s_cal.add_argument("--config", default="eva-orch.json")
    s_cal.add_argument("--demo", action="store_true")

    # doctor
    s_doc = sub.add_parser("doctor", help="diagnóstico de chaves, conectividade, relógio, Ollama e permissões")
    s_doc.add_argument("--config", default="eva-orch.json")
    s_doc.add_argument("--demo", action="store_true")

    # up (zero-config: detecta chaves + Ollama e sobe proxy OpenAI + painel)
    s_up = sub.add_parser("up", help="zero-config: detecta chaves/Ollama e sobe Proxy OpenAI (/v1) + Painel Web")
    s_up.add_argument("--host", default="127.0.0.1")
    s_up.add_argument("--port", type=int, default=8765)
    s_up.add_argument("--token")
    s_up.add_argument("--allow-paid", action="store_true", help="permite usar provedores pagos detectados")
    s_up.add_argument("--no-ollama", action="store_true", help="nao sonda Ollama local")
    s_up.add_argument("--demo", action="store_true", help="forca provedores falsos offline")

    # proxy (sobe proxy OpenAI + painel a partir de eva-orch.json)
    s_proxy = sub.add_parser("proxy", help="sobe o proxy local OpenAI-compativel (/v1) junto com o painel")
    s_proxy.add_argument("--config", default="eva-orch.json")
    s_proxy.add_argument("--host", default="127.0.0.1")
    s_proxy.add_argument("--port", type=int, default=8765)
    s_proxy.add_argument("--token")
    s_proxy.add_argument("--demo", action="store_true")

    # dashboard
    s_dash = sub.add_parser("dashboard", help="sobe o painel web local em tempo real")
    s_dash.add_argument("--config", default="eva-orch.json")
    s_dash.add_argument("--host", default="127.0.0.1")
    s_dash.add_argument("--port", type=int, default=8765)
    s_dash.add_argument("--token")
    s_dash.add_argument("--demo", action="store_true")

    a = p.parse_args(argv)

    if a.cmd == "init":
        destino = Path("eva-orch.json")
        if destino.exists() and not a.force:
            print("eva-orch.json já existe; use --force para sobrescrever.")
        else:
            if a.demo:
                build_demo_config().to_file(destino)
                print("Criado eva-orch.json (modo DEMO offline) e workspace/.")
            elif a.free:
                build_free_profile_config().to_file(destino)
                print("Criado eva-orch.json (perfil pessoal GRATUITO: 3 provedores + 1 local) e workspace/.")
            else:
                shutil.copy(Path(__file__).with_name("default_config.json"), destino)
                print("Criado eva-orch.json (3 provedores + 1 local) e workspace/.")
            Path("workspace").mkdir(exist_ok=True)
            print("Próximos comandos:")
            print("  eva-orch providers status")
            print('  eva-orch run "seu objetivo" --dry-run')
            print("  eva-orch dashboard")
        return 0

    try:
        if a.cmd == "providers":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            if a.action == "test":
                assert orq.scheduler is not None
                for name, prov in orq.scheduler.providers.items():
                    st = asyncio.run(prov.health_check())
                    print(f"{name}: {'OK' if st.ok else 'FALHA'} ({st.latency_ms:.1f}ms) — {st.message}")
            else:
                _print_providers_table(orq)
            return 0

        if a.cmd == "quota":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            assert orq.quota_tracker is not None and orq.scheduler is not None
            if a.action == "set":
                if not a.provider or a.tokens is None:
                    raise EvaOrchError("Use --provider <nome> e --tokens <limite>.")
                orq.quota_tracker.update_window_limit(
                    a.provider, a.window, token_limit=a.tokens, confidence=ConfidenceLevel.MANUAL
                )
                if not a.demo and Path(a.config).exists():
                    orq.config.to_file(a.config)
                print(f"Cota atualizada: {a.provider}/{a.window} = {a.tokens} tokens (confiança: manual).")
            else:
                _print_providers_table(orq)
            return 0

        if a.cmd == "agents":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False) if (a.demo or Path(a.config).exists()) else Orchestrator.from_config(a.config)
            for ag in orq.agents.values():
                ferr = ", ".join(t.name for t in ag.tools) or "-"
                print(f"{ag.name:<14} [tier>={ag.min_tier.value}] {ag.description}  [tools: {ferr}]")
            return 0

        if a.cmd == "plan":
            orq = _load_orchestrator(a.config, demo=a.demo, strategy=a.strategy, verbose=False)
            steps = orq.plan(a.objetivo)
            sim = orq.simulate_plan(steps)
            print(json.dumps({"plano": [s.__dict__ for s in steps], "simulacao": sim}, ensure_ascii=False, indent=2))
            return 0

        if a.cmd == "runs":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            for r in orq.state_store.list_runs(30):
                print(f"{r['run_id']}  [{r['status']:<12}]  {r['objetivo'][:70]}")
            return 0

        if a.cmd == "report":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            run = orq.state_store.get_run(a.run_id)
            if not run:
                raise EvaOrchError(f"Execução não encontrada: {a.run_id}")
            costs = orq.quota_tracker.get_cost_breakdown() if orq.quota_tracker else None
            content = (
                render_report_html(run, cost_breakdown=costs)
                if a.format == "html"
                else render_report_markdown(run, cost_breakdown=costs)
            )
            if a.out:
                Path(a.out).write_text(content, encoding="utf-8")
                print(f"Relatório salvo em {a.out}")
            else:
                print(content)
            return 0

        if a.cmd == "resume":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=True)
            res = orq.resume(a.run_id, auto_resume=a.auto_resume)
            print("\n" + "=" * 60 + "\n" + str(res.get("final", "")) + "\n" + "=" * 60)
            return 0

        if a.cmd == "up":
            import uvicorn

            if a.demo:
                cfg, notes = build_demo_config(), ["Modo DEMO offline ativado"]
            else:
                cfg, notes = auto_discover_config(
                    probe_ollama=not a.no_ollama,
                    allow_paid=a.allow_paid,
                    fallback_demo=True,
                )
            orq = Orchestrator.from_model_config(cfg, verbose=False)
            app = create_dashboard_app(orq, token=a.token)
            print("=== eva-orch up (Proxy OpenAI + Painel em Tempo Real) ===")
            for n in notes:
                print(f"  - {n}")
            print(f"Painel Web : http://{a.host}:{a.port}/")
            print(f"OpenAI URL : http://{a.host}:{a.port}/v1")
            print("Modelos    : eva-auto | eva-free | eva-private | eva-best | eva-cheap")
            uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
            return 0

        if a.cmd in ("dashboard", "proxy"):
            import uvicorn

            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            app = create_dashboard_app(orq, token=a.token)
            print(f"Painel eva-orch em http://{a.host}:{a.port}/")
            print(f"Proxy OpenAI em   http://{a.host}:{a.port}/v1")
            uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
            return 0

        if a.cmd == "calibrate":
            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            board = orq.calibration.leaderboard()
            print(f"{'PROVEDOR/MODELO':<30} {'AGENTE':<14} {'SCORE':<7} {'1A_PASS':<8} {'NOTA':<6} {'RETRAB':<7} {'DRIFT'}")
            print("-" * 88)
            for x in board:
                print(
                    f"{x.provider + '/' + x.model:<30} {x.agent:<14} {x.empirical_score:<7.3f} "
                    f"{x.first_pass_rate * 100:<7.0f}% {x.avg_review_score:<6.1f} {x.rework_multiplier:<6.2f}x "
                    f"{'SIM' if x.drift_detected else 'nao'}"
                )
            recs = orq.calibration.get_recommendations()
            if recs:
                print("\nRecomendacoes Canario:")
                for rec in recs:
                    print(f"  [{rec.verdict}] {rec.agent}: {rec.reason}")
            return 0

        if a.cmd == "doctor":
            from datetime import datetime, timezone

            orq = _load_orchestrator(a.config, demo=a.demo, verbose=False)
            assert orq.scheduler is not None
            print("=== eva-orch doctor ===")
            print(f"Relógio UTC: {datetime.now(timezone.utc).isoformat()}")
            ws = Path(orq.config.workspace)
            ws.mkdir(parents=True, exist_ok=True)
            print(f"Workspace: {ws.resolve()} (gravável: OK)")
            print(f"Modo gratuito: {'ativo' if orq.config.free_mode.enabled else 'inativo'} | paid_budget_usd={orq.config.budget.paid_budget_usd}")
            for name, prov in orq.scheduler.providers.items():
                has_key = True if (prov.config.is_local or prov.provider_type == "fake") else bool(prov.config.resolve_api_key())
                st = asyncio.run(prov.health_check())
                print(
                    f"  - {name:<16} [{prov.config.camada:<8}] chave={'OK' if has_key else 'AUSENTE':<7} "
                    f"saude={'OK' if st.ok else 'FALHA':<5} treina={prov.config.treina_com_seus_dados}"
                )
            return 0

        if a.cmd == "run":
            eff_strategy = "somente-gratuito" if a.free_only else a.strategy
            orq = _load_orchestrator(
                a.config,
                demo=a.demo,
                strategy=eff_strategy,
                approve_mode=a.approve_mode,
                budget_usd=a.budget,
                verbose=not a.quiet,
            )
            if orq.config.policies.approve_mode != "auto":
                orq.approval_gate.callback = _interactive_approval

            if a.dashboard:
                import uvicorn

                app = create_dashboard_app(orq)
                host = orq.config.dashboard.host
                port = orq.config.dashboard.port
                print(f"Painel web ativo em http://{host}:{port}/", file=sys.stderr)
                threading.Thread(
                    target=uvicorn.run,
                    args=(app,),
                    kwargs={"host": host, "port": port, "log_level": "error"},
                    daemon=True,
                ).start()

            pipe = [x.strip() for x in a.pipeline.split(",")] if a.pipeline else None
            r = orq.run(a.objetivo, mode=a.mode, pipeline=pipe, dry_run=a.dry_run, auto_resume=a.auto_resume)
            print("\n" + "=" * 60 + "\n" + str(r.get("final", "")) + "\n" + "=" * 60)
            if r.get("dry_run"):
                print(json.dumps(r.get("simulacao", {}), ensure_ascii=False, indent=2))
            elif r.get("arquivo_log"):
                print(f"Log completo: {r['arquivo_log']}")
            return 0

    except (EvaOrchError, FileNotFoundError, ValueError) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
