"""Exportação de relatórios de execução em Markdown e HTML."""
from __future__ import annotations

import html
from typing import Any, Dict, List


def render_report_markdown(
    run: Dict[str, Any],
    *,
    cost_breakdown: Dict[str, Any] | None = None,
    timeline: List[Dict[str, Any]] | None = None,
    alerts: List[Dict[str, Any]] | None = None,
) -> str:
    lines: List[str] = [
        f"# Relatório de Execução — `{run.get('run_id', 'sem-id')}`",
        "",
        f"- **Objetivo**: {run.get('objetivo', '')}",
        f"- **Modo**: `{run.get('modo', 'plan')}`",
        f"- **Status**: `{run.get('status', 'desconhecido')}`",
        f"- **Criado em**: {run.get('created_at', '-')}",
        f"- **Atualizado em**: {run.get('updated_at', '-')}",
        "",
        "## Plano e Provedores Utilizados",
        "",
        "| Passo | Agente | Provedor/Modelo | Dependências |",
        "|---|---|---|---|",
    ]
    provs = run.get("providers_used") or {}
    for s in run.get("plano") or []:
        sid = s.get("id", "")
        deps = ", ".join(s.get("depends_on") or []) or "-"
        lines.append(f"| `{sid}` | {s.get('agent', '')} | `{provs.get(sid, '-')}` | {deps} |")

    if cost_breakdown and cost_breakdown.get("by_provider"):
        lines.extend(["", "## Custos e Consumo por Provedor (estimado)", "", "| Provedor | Chamadas | Tokens | Custo (USD) |", "|---|---|---|---|"])
        for pname, st in cost_breakdown["by_provider"].items():
            lines.append(f"| {pname} | {int(st['calls'])} | {int(st['tokens'])} | ${st['cost_usd']:.6f} |")

    if timeline:
        lines.extend(["", "## Linha do Tempo de Rodízio", ""])
        for ev in timeline[-40:]:
            lines.append(f"- `{ev.get('timestamp', '')}` **{ev.get('provider', '')}** ({ev.get('kind', '')}): {ev.get('detail', '')}")

    if alerts:
        lines.extend(["", "## Alertas", ""])
        for a in alerts[-20:]:
            lines.append(f"- `{a.get('timestamp', '')}` [{a.get('provider', '')}] {a.get('message', '')}")

    lines.extend(["", "## Entrega Final", "", str(run.get("final") or "(ainda não concluída)"), ""])
    return "\n".join(lines)


def render_report_html(
    run: Dict[str, Any],
    *,
    cost_breakdown: Dict[str, Any] | None = None,
    timeline: List[Dict[str, Any]] | None = None,
    alerts: List[Dict[str, Any]] | None = None,
) -> str:
    md = render_report_markdown(run, cost_breakdown=cost_breakdown, timeline=timeline, alerts=alerts)
    escaped = html.escape(md)
    title = html.escape(f"Relatório osquestreis — {run.get('run_id', '')}")
    return (
        "<!doctype html><html lang='pt-BR'><head><meta charset='utf-8'>"
        f"<title>{title}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;background:#0f172a;color:#e2e8f0;}"
        "pre{white-space:pre-wrap;background:#1e293b;padding:1.25rem;border-radius:10px;line-height:1.5;}</style>"
        f"</head><body><h1>{title}</h1><pre>{escaped}</pre></body></html>"
    )
