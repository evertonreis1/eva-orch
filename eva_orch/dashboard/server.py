"""Servidor FastAPI do painel web local em tempo real (localhost + token + SSE)."""
from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..orchestrator import Orchestrator
from ..reports import render_report_html, render_report_markdown
from ..security.redaction import redact_obj
from ..types import ConfidenceLevel
from .proxy import create_proxy_router


class QuotaEditRequest(BaseModel):
    window_name: str = "diaria"
    token_limit: Optional[int] = None
    request_limit: Optional[int] = None
    cost_limit_usd: Optional[float] = None


class RunTriggerRequest(BaseModel):
    objetivo: str
    mode: str = "plan"
    strategy: Optional[str] = None
    dry_run: bool = False


class ConfigUpdateRequest(BaseModel):
    strategy: Optional[str] = None
    allow_quality_degradation: Optional[bool] = None
    approve_mode: Optional[str] = None


def _provider_visual_state(orq: Orchestrator, name: str) -> tuple[str, str]:
    assert orq.scheduler is not None and orq.quota_tracker is not None
    if orq.scheduler.is_paused(name):
        return "pausado", "Pausado manualmente pelo usuário"
    cb = orq.scheduler.circuit_state(name)
    if cb.value == "aberto":
        return "indisponivel", "Circuit breaker aberto após falhas consecutivas"
    if orq.quota_tracker.is_exhausted(name):
        return "indisponivel", "Cota esgotada ou atingiu reserva de segurança"
    if orq.scheduler.is_in_cooldown(name):
        return "limitado", "Em cooldown temporário após limite de taxa (429)"
    windows = orq.quota_tracker.get_provider_windows(name)
    max_pct = max((w.used_pct for w in windows), default=0.0)
    if max_pct >= 85.0 or cb.value == "meio-aberto":
        return "degradado", f"Uso elevado ({max_pct:.1f}%) ou recuperando"
    return "saudavel", "Operando normalmente"


def create_dashboard_app(
    orchestrator: Orchestrator,
    *,
    token: Optional[str] = None,
) -> FastAPI:
    """Cria a aplicação FastAPI vinculada a um Orchestrator multi-provedor."""
    api_token = token if token is not None else (orchestrator.config.dashboard.token or secrets.token_urlsafe(18))
    static_dir = Path(__file__).with_name("static")

    app = FastAPI(title="eva-orch dashboard", version="0.3.0")
    app.state.token = api_token
    app.state.orchestrator = orchestrator

    _allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}

    @app.middleware("http")
    async def verify_host_header(request: Request, call_next):
        host_hdr = (request.headers.get("host") or "").split(":")[0].lower()
        if host_hdr and host_hdr not in _allowed_hosts:
            return JSONResponse(
                status_code=403,
                content={"detail": f"Cabeçalho Host não permitido (somente localhost): {host_hdr}"},
            )
        return await call_next(request)

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    def verify_auth(
        authorization: Optional[str] = Header(default=None),
        q_token: Optional[str] = Query(default=None, alias="token"),
    ) -> None:
        if not api_token:
            return
        bearer = ""
        if authorization and authorization.lower().startswith("bearer "):
            bearer = authorization[7:].strip()
        if bearer == api_token or q_token == api_token:
            return
        raise HTTPException(status_code=401, detail="Token de acesso inválido ou ausente.")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        html_path = static_dir / "index.html"
        if not html_path.exists():
            return "<h1>eva-orch dashboard</h1>"
        content = html_path.read_text(encoding="utf-8")
        # Injeta token localmente (servidor escuta apenas 127.0.0.1 por padrão)
        return content.replace("__EVA_TOKEN_PLACEHOLDER__", api_token)

    @app.get("/api/health")
    async def api_health() -> Dict[str, Any]:
        return {"ok": True, "service": "eva-orch-dashboard"}

    @app.get("/api/overview", dependencies=[Depends(verify_auth)])
    async def api_overview() -> Dict[str, Any]:
        assert orchestrator.scheduler is not None and orchestrator.quota_tracker is not None
        cards: List[Dict[str, Any]] = []
        for pname, prov in orchestrator.scheduler.providers.items():
            state, reason = _provider_visual_state(orchestrator, pname)
            windows = [w.model_dump(mode="json") for w in orchestrator.quota_tracker.get_provider_windows(pname)]
            stats = orchestrator.quota_tracker.get_recent_stats(pname)
            rl = orchestrator.quota_tracker.get_rate_limit(pname)
            cards.append(
                {
                    "name": pname,
                    "type": prov.provider_type,
                    "is_local": prov.config.is_local,
                    "camada": prov.config.camada,
                    "treina_com_seus_dados": prov.config.treina_com_seus_dados,
                    "trains_on_user_data": prov.config.trains_on_user_data(),
                    "models": [m.id for m in prov.config.models],
                    "state": state,
                    "reason": reason,
                    "paused": orchestrator.scheduler.is_paused(pname),
                    "forced": orchestrator.scheduler.get_forced_provider() == pname,
                    "circuit_breaker": orchestrator.scheduler.circuit_state(pname).value,
                    "safety_reserve_pct": prov.config.safety_reserve_pct,
                    "allowed_sensitivities": [s.value for s in prov.config.allowed_sensitivities],
                    "windows": windows,
                    "stats": stats,
                    "rate_limit": rl.model_dump(mode="json") if rl else None,
                }
            )
        return redact_obj(
            {
                "strategy": orchestrator.scheduler.config.strategy,
                "forced_provider": orchestrator.scheduler.get_forced_provider(),
                "free_mode": orchestrator.scheduler.free_mode.model_dump(mode="json"),
                "free_quota": orchestrator.quota_tracker.free_quota_summary(),
                "providers": cards,
                "active_tasks": list(orchestrator.active_tasks.values()),
                "recent_decisions": [d.model_dump(mode="json") for d in orchestrator.scheduler.decisions[-30:]],
                "timeline": orchestrator.scheduler.timeline[-100:],
                "costs": orchestrator.quota_tracker.get_cost_breakdown(),
                "alerts": [a.model_dump(mode="json") for a in orchestrator.quota_tracker.get_alerts(40)],
                "runs": orchestrator.state_store.list_runs(20),
                "agents": [
                    {
                        "name": a.name,
                        "description": a.description,
                        "min_tier": a.min_tier.value,
                        "data_sensitivity": a.data_sensitivity.value,
                        "tools": [t.name for t in a.tools],
                        "reviewed_by": a.reviewed_by,
                    }
                    for a in orchestrator.agents.values()
                ],
                "policies": orchestrator.config.policies.model_dump(mode="json"),
                "scheduler_config": orchestrator.scheduler.config.model_dump(mode="json"),
            }
        )

    @app.post("/api/providers/{name}/pause", dependencies=[Depends(verify_auth)])
    async def api_pause_provider(name: str) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        if name not in orchestrator.scheduler.providers:
            raise HTTPException(status_code=404, detail="Provedor não encontrado")
        orchestrator.scheduler.pause_provider(name)
        orchestrator.event_bus.emit("provider_paused", provider=name)
        return {"ok": True, "provider": name, "paused": True}

    @app.post("/api/providers/{name}/resume", dependencies=[Depends(verify_auth)])
    async def api_resume_provider(name: str) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        if name not in orchestrator.scheduler.providers:
            raise HTTPException(status_code=404, detail="Provedor não encontrado")
        orchestrator.scheduler.resume_provider(name)
        orchestrator.event_bus.emit("provider_resumed", provider=name)
        return {"ok": True, "provider": name, "paused": False}

    @app.post("/api/providers/{name}/force", dependencies=[Depends(verify_auth)])
    async def api_force_provider(name: str) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        if name == "none":
            orchestrator.scheduler.force_provider(None)
            orchestrator.event_bus.emit("provider_forced", provider=None)
            return {"ok": True, "forced_provider": None}
        if name not in orchestrator.scheduler.providers:
            raise HTTPException(status_code=404, detail="Provedor não encontrado")
        orchestrator.scheduler.force_provider(name)
        orchestrator.event_bus.emit("provider_forced", provider=name)
        return {"ok": True, "forced_provider": name}

    @app.post("/api/providers/{name}/quota", dependencies=[Depends(verify_auth)])
    async def api_edit_quota(name: str, body: QuotaEditRequest) -> Dict[str, Any]:
        assert orchestrator.quota_tracker is not None
        try:
            orchestrator.quota_tracker.update_window_limit(
                name,
                body.window_name,
                token_limit=body.token_limit,
                request_limit=body.request_limit,
                cost_limit_usd=body.cost_limit_usd,
                confidence=ConfidenceLevel.MANUAL,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        orchestrator.event_bus.emit("quota_updated", provider=name, window=body.window_name)
        return {"ok": True}

    @app.post("/api/providers/{name}/test", dependencies=[Depends(verify_auth)])
    async def api_test_provider(name: str) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        prov = orchestrator.scheduler.providers.get(name)
        if not prov:
            raise HTTPException(status_code=404, detail="Provedor não encontrado")
        status = await prov.health_check()
        return status.model_dump(mode="json")

    @app.get("/api/runs/{run_id}", dependencies=[Depends(verify_auth)])
    async def api_get_run(run_id: str) -> Dict[str, Any]:
        run = orchestrator.state_store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Execução não encontrada")
        return redact_obj(run)

    @app.post("/api/runs", dependencies=[Depends(verify_auth)])
    async def api_trigger_run(body: RunTriggerRequest) -> Dict[str, Any]:
        if body.strategy and orchestrator.scheduler:
            orchestrator.scheduler.config.strategy = body.strategy  # type: ignore[assignment]
        res = await orchestrator.arun(body.objetivo, mode=body.mode, dry_run=body.dry_run)
        return redact_obj(res)

    @app.post("/api/runs/{run_id}/cancel", dependencies=[Depends(verify_auth)])
    async def api_cancel_run(run_id: str) -> Dict[str, Any]:
        orchestrator.cancel_run(run_id)
        return {"ok": True, "run_id": run_id}

    @app.post("/api/runs/{run_id}/resume", dependencies=[Depends(verify_auth)])
    async def api_resume_run(run_id: str) -> Dict[str, Any]:
        res = await orchestrator.aresume(run_id)
        return redact_obj(res)

    @app.get("/api/runs/{run_id}/report", dependencies=[Depends(verify_auth)])
    async def api_export_report(
        run_id: str,
        fmt: str = Query(default="md", pattern="^(md|html)$"),
    ):
        run = orchestrator.state_store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Execução não encontrada")
        costs = orchestrator.quota_tracker.get_cost_breakdown() if orchestrator.quota_tracker else None
        timeline = orchestrator.scheduler.timeline if orchestrator.scheduler else []
        alerts = [a.model_dump(mode="json") for a in orchestrator.quota_tracker.get_alerts(30)] if orchestrator.quota_tracker else []
        if fmt == "html":
            return HTMLResponse(render_report_html(run, cost_breakdown=costs, timeline=timeline, alerts=alerts))
        return PlainTextResponse(render_report_markdown(run, cost_breakdown=costs, timeline=timeline, alerts=alerts), media_type="text/markdown")

    @app.post("/api/config/preview", dependencies=[Depends(verify_auth)])
    async def api_preview_config(body: ConfigUpdateRequest) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        prev_strategy = orchestrator.scheduler.config.strategy
        if body.strategy:
            orchestrator.scheduler.config.strategy = body.strategy  # type: ignore[assignment]
        try:
            from ..orchestrator import Step

            sample_steps = [
                Step("s1", next(iter(orchestrator.agents.keys())), "Simulação de configuração", [], estimativa_tokens=1500)
            ]
            sim = orchestrator.simulate_plan(sample_steps)
        finally:
            orchestrator.scheduler.config.strategy = prev_strategy
        return {"valid": True, "preview": sim}

    @app.post("/api/config", dependencies=[Depends(verify_auth)])
    async def api_update_config(body: ConfigUpdateRequest) -> Dict[str, Any]:
        assert orchestrator.scheduler is not None
        if body.strategy:
            orchestrator.scheduler.config.strategy = body.strategy  # type: ignore[assignment]
            orchestrator.config.scheduler.strategy = body.strategy  # type: ignore[assignment]
        if body.allow_quality_degradation is not None:
            orchestrator.scheduler.config.allow_quality_degradation = body.allow_quality_degradation
        if body.approve_mode:
            orchestrator.config.policies.approve_mode = body.approve_mode  # type: ignore[assignment]
        orchestrator.event_bus.emit("config_updated", strategy=orchestrator.scheduler.config.strategy)
        return {"ok": True, "strategy": orchestrator.scheduler.config.strategy}

    @app.get("/api/calibration", dependencies=[Depends(verify_auth)])
    async def api_calibration() -> Dict[str, Any]:
        board = [x.model_dump(mode="json") for x in orchestrator.calibration.leaderboard()]
        recs = [r.model_dump(mode="json") for r in orchestrator.calibration.get_recommendations()]
        drifts = [x for x in board if x["drift_detected"]]
        return {"leaderboard": board, "recommendations": recs, "drift_alerts": drifts}

    @app.post("/api/quota/reconcile", dependencies=[Depends(verify_auth)])
    async def api_reconcile_quota() -> Dict[str, Any]:
        if orchestrator.reconciler is None:
            return {"ok": True, "reconciled": []}
        recs = await orchestrator.reconciler.reconcile_once()
        return {"ok": True, "reconciled": [r.model_dump(mode="json") for r in recs]}

    @app.get("/api/events/history", dependencies=[Depends(verify_auth)])
    async def api_events_history(event_type: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        return orchestrator.event_bus.history(event_type=event_type, limit=limit)

    @app.get("/api/events", dependencies=[Depends(verify_auth)])
    async def api_events_sse() -> StreamingResponse:
        queue = orchestrator.event_bus.subscribe_async()

        async def _gen() -> AsyncIterator[str]:
            try:
                yield f"data: {json.dumps({'type': 'connected'})}\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                orchestrator.event_bus.unsubscribe_async(queue)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    app.include_router(create_proxy_router(orchestrator, verify_auth))

    return app
