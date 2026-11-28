"""Orquestrador multi-provedor: planeja DAG, delega em paralelo, revisa, faz checkpoint e retoma."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Tuple

from .agent import Agent
from .calibration import CalibrationEngine
from .config import EvaOrchConfig
from .errors import (
    BudgetExceededError,
    EvaOrchError,
    NoAvailableProviderError,
)
from .events import EventBus
from .mcp_client import MCPClient
from .memory import StateStore
from .providers import ProviderAdapter, create_provider
from .quota import Clock, QuotaTracker, SystemClock, UsageReconciler
from .scheduler import ProviderScheduler
from .security.policies import ApprovalCallback, ApprovalGate
from .security.redaction import redact_obj
from .tools import Tool, builtin_tools
from .types import (
    CompletionRequest,
    DataSensitivity,
    Message,
    QualityTier,
    Role,
    TaskRequirements,
)
from .utils import extract_json, text_of

MODELO_PADRAO = "claude-sonnet-4-20250514"


@dataclass
class Step:
    id: str
    agent: str
    task: str
    depends_on: List[str] = field(default_factory=list)
    criterio_pronto: str = ""
    estimativa_tokens: int = 1000
    data_sensitivity: str = "publico"


def _run_coro_sync(coro: Coroutine[Any, Any, Any]) -> Any:
    """Executa uma corrotina a partir de código síncrono com segurança."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class Orchestrator:
    """Orquestrador de agentes compatível com cliente legado e arquitetura multi-provedor."""

    def __init__(
        self,
        agents: List[Agent],
        client: Any = None,
        model: str = MODELO_PADRAO,
        workspace: str = "workspace",
        max_parallel: int = 4,
        max_review_rounds: int = 2,
        verbose: bool = True,
        *,
        scheduler: Optional[ProviderScheduler] = None,
        quota_tracker: Optional[QuotaTracker] = None,
        state_store: Optional[StateStore] = None,
        event_bus: Optional[EventBus] = None,
        calibration: Optional[CalibrationEngine] = None,
        config: Optional[EvaOrchConfig] = None,
        approval_callback: Optional[ApprovalCallback] = None,
        clock: Optional[Clock] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        if not agents:
            raise EvaOrchError("Informe ao menos um agente.")
        self.agents: Dict[str, Agent] = {a.name: a for a in agents}
        self._client = client
        self.model = model
        self.workspace = Path(workspace)
        self.max_parallel = max_parallel
        self.max_review_rounds = max_review_rounds
        self.verbose = verbose
        self.config = config or EvaOrchConfig(workspace=workspace, max_parallel=max_parallel, max_review_rounds=max_review_rounds)
        self.clock: Clock = clock or (scheduler.clock if scheduler else SystemClock())
        self._sleep = sleep_fn or asyncio.sleep
        self.scheduler = scheduler
        self.quota_tracker = quota_tracker or (scheduler.quota_tracker if scheduler else None)
        self.state_store = state_store or StateStore(
            Path(self.config.state_dir) / "state.db" if scheduler is not None else ":memory:",
            clock=self.clock,
        )
        self.event_bus = event_bus or EventBus(clock=self.clock, redact=self.config.policies.redact_secrets)
        self.calibration = calibration or CalibrationEngine(
            Path(self.config.state_dir) / "calibration.db" if scheduler is not None else ":memory:",
            clock=self.clock,
            event_bus=self.event_bus,
        )
        if self.scheduler is not None and self.scheduler.calibration_engine is None:
            self.scheduler.calibration_engine = self.calibration
        self.reconciler: Optional[UsageReconciler] = (
            UsageReconciler(
                self.quota_tracker,
                self.config.providers,
                event_bus=self.event_bus,
            )
            if self.quota_tracker is not None
            else None
        )
        self.approval_gate = ApprovalGate(self.config.policies, callback=approval_callback)

        self._lock = threading.Lock()
        self.log: List[Dict[str, Any]] = []
        self._cancelled_runs: set[str] = set()
        self._paused_runs: set[str] = set()
        self.active_tasks: Dict[str, Dict[str, Any]] = {}

    # ---------- infraestrutura legada ----------
    @property
    def client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as e:
                raise EvaOrchError("Instale o SDK: pip install 'eva-orch[anthropic]'") from e
            self._client = anthropic.Anthropic()
        return self._client

    def _emit(self, evento: str, **dados: Any) -> None:
        clean = redact_obj(dados) if self.config.policies.redact_secrets else dados
        with self._lock:
            self.log.append({"t": round(time.time(), 2), "evento": evento, **clean})
            if self.verbose:
                print(
                    f"[eva-orch] {evento}: " + " | ".join(f"{k}={str(v)[:90]}" for k, v in clean.items()),
                    file=sys.stderr,
                )
        self.event_bus.emit(evento, **clean)

    def _llm(self, system: str, prompt: str, max_tokens: int = 1500) -> str:
        r = self.client.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        return text_of(r)

    async def _allm(
        self,
        system: str,
        prompt: str,
        *,
        max_tokens: int = 1500,
        min_tier: QualityTier = QualityTier.B,
        agent_name: str = "sistema",
        task_id: Optional[str] = None,
        excluded_providers: Optional[List[str]] = None,
    ) -> Tuple[str, str, str]:
        assert self.scheduler is not None
        reqs = TaskRequirements(
            min_tier=min_tier,
            estimated_tokens=max(100, len(prompt) // 4 + min(max_tokens // 4, 400)),
            agent_name=agent_name,
            excluded_providers=list(excluded_providers or []),
        )
        resp, dec = await self.scheduler.execute_with_failover(
            lambda m: CompletionRequest(
                model=m,
                system=system,
                messages=[Message.text(Role.USER, prompt)],
                max_tokens=max_tokens,
            ),
            reqs,
            task_id=task_id,
        )
        return resp.text(), (dec.chosen_provider or ""), (dec.chosen_model or "")

    def _catalogo(self) -> str:
        return "\n".join(f"- {a.name}: {a.description}" for a in self.agents.values())

    # ---------- validação de DAG (inclui detecção de ciclos) ----------
    def _validar(self, steps: List[Step]) -> None:
        if not steps:
            raise EvaOrchError("Plano vazio.")
        if len(steps) > self.config.budget.max_steps:
            raise BudgetExceededError(
                f"Plano possui {len(steps)} passos, acima do limite ({self.config.budget.max_steps})."
            )
        ids = [s.id for s in steps]
        if len(set(ids)) != len(ids):
            raise EvaOrchError("IDs de passos duplicados.")
        for s in steps:
            if s.agent not in self.agents:
                raise EvaOrchError(f"Agente inexistente no plano: {s.agent}")
            for d in s.depends_on:
                if d not in ids:
                    raise EvaOrchError(f"Dependência inexistente: {d}")

        # Detecção de ciclo via ordenação topológica (Kahn)
        indegree = {s.id: len(s.depends_on) for s in steps}
        children: Dict[str, List[str]] = {s.id: [] for s in steps}
        for s in steps:
            for d in s.depends_on:
                children[d].append(s.id)
        queue = [sid for sid, deg in indegree.items() if deg == 0]
        visited = 0
        while queue:
            cur = queue.pop(0)
            visited += 1
            for nxt in children[cur]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        if visited != len(steps):
            raise EvaOrchError("Dependência circular detectada no plano (DAG inválido).")

    def _plan_prompt(self, objetivo: str) -> str:
        return (
            f"Agentes disponíveis:\n{self._catalogo()}\n\nObjetivo do projeto:\n{objetivo}\n\n"
            "Quebre o objetivo em subtarefas formando um DAG sem ciclos. Use SOMENTE os agentes listados. "
            "Passos independentes devem ter depends_on vazio para rodarem em paralelo. "
            'Responda APENAS com JSON: [{"id":"s1","agente":"nome","tarefa":"...","depends_on":[],'
            '"criterio_pronto":"...","estimativa_tokens":1000}]'
        )

    def _parse_steps(self, raw_text: str) -> List[Step]:
        bruto = extract_json(raw_text)
        if not isinstance(bruto, list):
            raise ValueError("O plano deve ser uma lista JSON.")
        steps = [
            Step(
                id=str(s["id"]),
                agent=str(s["agente"]),
                task=str(s["tarefa"]),
                depends_on=[str(d) for d in s.get("depends_on", [])],
                criterio_pronto=str(s.get("criterio_pronto", "")),
                estimativa_tokens=int(s.get("estimativa_tokens", 1000)),
                data_sensitivity=str(s.get("data_sensitivity", "publico")),
            )
            for s in bruto
        ]
        self._validar(steps)
        return steps

    # ---------- planejamento ----------
    def plan(self, objetivo: str) -> List[Step]:
        if self.scheduler is not None:
            return _run_coro_sync(self.aplan(objetivo))
        prompt = self._plan_prompt(objetivo)
        ultimo_erro: Optional[Exception] = None
        for _ in range(2):
            try:
                return self._parse_steps(self._llm("Você é o planejador de um time de agentes de IA.", prompt))
            except (ValueError, KeyError, TypeError, EvaOrchError) as e:
                ultimo_erro = e
                prompt += f"\n\nSua resposta anterior era inválida ({e}). Corrija."
        raise EvaOrchError(f"Não consegui gerar um plano válido: {ultimo_erro}")

    async def aplan(self, objetivo: str) -> List[Step]:
        prompt = self._plan_prompt(objetivo)
        ultimo_erro: Optional[Exception] = None
        for _ in range(2):
            try:
                txt, _, _ = await self._allm(
                    "Você é o planejador de um time de agentes de IA.",
                    prompt,
                    min_tier=self.config.scheduler.planner_min_tier,
                    agent_name="planejador",
                )
                return self._parse_steps(txt)
            except (ValueError, KeyError, TypeError, EvaOrchError) as e:
                ultimo_erro = e
                prompt += f"\n\nSua resposta anterior era inválida ({e}). Corrija."
        raise EvaOrchError(f"Não consegui gerar um plano válido: {ultimo_erro}")

    def simulate_plan(self, steps: List[Step]) -> Dict[str, Any]:
        """Executa modo sombra (dry-run) para estimar consumo por provedor antes de rodar."""
        if self.scheduler is None:
            return {"fits_quota": True, "confidence": "estimado", "by_provider": {}, "steps": [], "warnings": []}
        items: List[Tuple[str, TaskRequirements]] = []
        for s in steps:
            ag = self.agents[s.agent]
            items.append(
                (
                    s.id,
                    TaskRequirements(
                        needs_tools=bool(ag.tools),
                        min_tier=ag.min_tier,
                        data_sensitivity=DataSensitivity(s.data_sensitivity),
                        estimated_tokens=s.estimativa_tokens,
                        agent_name=ag.name,
                        preferred_providers=list(ag.preferred_providers),
                        strategy_override=ag.strategy,
                    ),
                )
            )
        sim = self.scheduler.dry_run_plan(items)
        if not sim["fits_quota"]:
            sim["free_scenarios"] = [
                "fazer_essencial_hoje: executar apenas os passos prioritários que cabem na cota gratuita atual",
                "distribuir_em_dias: salvar checkpoint e usar --auto-resume após a próxima renovação",
                "usar_local: habilitar fallback para modelo local (Ollama) nas tarefas elegíveis",
                "autorizar_pago: habilitar free_mode.paid_confirmed=true e budget.paid_budget_usd > 0",
            ]
        return sim

    # ---------- execução legada síncrona ----------
    def _executar_passo(self, step: Step, objetivo: str, prontos: Dict[str, str]) -> str:
        agente = self.agents[step.agent]
        contexto = f"Objetivo geral do projeto: {objetivo}\n"
        for d in step.depends_on:
            contexto += f"\n--- Resultado do passo {d} ---\n{prontos[d]}\n"
        self._emit("inicio", passo=step.id, agente=step.agent, tarefa=step.task)
        saida = agente.run(self.client, self.model, step.task, contexto)

        if agente.reviewed_by:
            revisor = self.agents[agente.reviewed_by]
            for rodada in range(1, self.max_review_rounds + 1):
                veredito = revisor.run(
                    self.client,
                    self.model,
                    f"Revise o resultado abaixo para a tarefa: {step.task}\n\nResultado:\n{saida}\n\n"
                    "Responda começando com APROVADO se estiver bom; senão comece com REPROVADO e liste o que corrigir.",
                    contexto,
                )
                aprovado = self._parse_review_verdict(veredito)[0]
                self._emit("revisao", passo=step.id, revisor=revisor.name, rodada=rodada, aprovado=aprovado)
                if aprovado:
                    break
                saida = agente.run(
                    self.client,
                    self.model,
                    f"{step.task}\n\nSua versão anterior:\n{saida}\n\nFeedback do revisor:\n{veredito}\n\nCorrija.",
                    contexto,
                )
        self._emit("fim", passo=step.id, agente=step.agent)
        return saida

    def execute(self, steps: List[Step], objetivo: str) -> Dict[str, str]:
        prontos: Dict[str, str] = {}
        pendentes = {s.id: s for s in steps}
        while pendentes:
            ondas = [s for s in pendentes.values() if all(d in prontos for d in s.depends_on)]
            if not ondas:
                raise EvaOrchError("Dependência circular no plano.")
            with ThreadPoolExecutor(max_workers=self.max_parallel) as ex:
                saidas = list(ex.map(lambda s: self._executar_passo(s, objetivo, prontos), ondas))
            for s, out in zip(ondas, saidas):
                prontos[s.id] = out
                del pendentes[s.id]
        return prontos

    # ---------- qualidade em camadas ----------
    @staticmethod
    def _parse_review_verdict(text: str) -> Tuple[bool, str]:
        stripped = text.strip()
        if stripped.upper().startswith("APROVADO"):
            return True, stripped
        if stripped.upper().startswith("REPROVADO"):
            return False, stripped
        try:
            data = extract_json(stripped)
            if isinstance(data, dict) and "aprovado" in data:
                aprov = bool(data["aprovado"])
                resumo = str(data.get("resumo", ""))
                problemas = data.get("problemas") or []
                detalhe = f"{resumo} Problemas: {problemas}" if problemas else resumo
                return aprov, detalhe or stripped
        except ValueError:
            pass
        return False, stripped

    # ---------- execução multi-provedor assíncrona com checkpoint ----------
    def cancel_run(self, run_id: str) -> None:
        self._cancelled_runs.add(run_id)

    def pause_run(self, run_id: str) -> None:
        self._paused_runs.add(run_id)

    def unpause_run(self, run_id: str) -> None:
        self._paused_runs.discard(run_id)

    async def _aexecutar_passo(
        self,
        run_id: str,
        step: Step,
        objetivo: str,
        prontos: Dict[str, str],
        providers_used: Dict[str, str],
    ) -> str:
        assert self.scheduler is not None
        agente = self.agents[step.agent]
        contexto = f"Objetivo geral do projeto: {objetivo}\n"
        if step.criterio_pronto:
            contexto += f"Critério de pronto: {step.criterio_pronto}\n"
        for d in step.depends_on:
            # Contexto enxuto: resumo até 4000 chars
            res = prontos[d]
            if len(res) > 4000:
                ref_dir = Path(self.config.state_dir) / "artifacts" / run_id
                ref_dir.mkdir(parents=True, exist_ok=True)
                ref_file = ref_dir / f"{d}.txt"
                ref_file.write_text(res, encoding="utf-8")
                res = res[:3800] + f"\n...[truncado; conteúdo integral em {ref_file}]"
            contexto += f"\n--- Resultado do passo {d} ---\n{res}\n"

        self.active_tasks[step.id] = {
            "run_id": run_id,
            "step_id": step.id,
            "agent": step.agent,
            "task": step.task,
            "status": "running",
        }
        self._emit("inicio", run_id=run_id, passo=step.id, agente=step.agent, tarefa=step.task)

        sensitivity = DataSensitivity(step.data_sensitivity)
        res_obj = await agente.arun(
            self.scheduler,
            step.task,
            contexto,
            task_id=step.id,
            approval_gate=self.approval_gate,
            event_bus=self.event_bus,
            data_sensitivity=sensitivity,
        )
        saida = res_obj.output
        producer_provider = res_obj.providers_used[-1] if res_obj.providers_used else ""
        producer_model = res_obj.models_used[-1] if res_obj.models_used else ""
        providers_used[step.id] = f"{producer_provider}/{producer_model}" if producer_provider else "desconhecido"

        reviews_done = 0
        approved_first_pass = True
        last_review_score = 8.5
        total_step_tokens = res_obj.total_tokens
        first_attempt_tokens = max(1, res_obj.total_tokens)
        if agente.reviewed_by and agente.reviewed_by in self.agents:
            revisor = self.agents[agente.reviewed_by]
            for rodada in range(1, self.max_review_rounds + 1):
                reviews_done = rodada
                excl = (
                    [producer_provider]
                    if self.config.scheduler.prefer_different_reviewer_provider
                    and producer_provider
                    and len(self.scheduler.providers) > 1
                    else []
                )
                review_prompt = (
                    f"Revise o resultado abaixo para a tarefa: {step.task}\n\n"
                    f"Resultado:\n{saida}\n\n"
                    'Responda em JSON: {"aprovado": true/false, "nota": 0-10, "resumo": "...", "problemas": [...]}.'
                )
                try:
                    rev_res = await revisor.arun(
                        self.scheduler,
                        review_prompt,
                        contexto,
                        task_id=f"{step.id}:rev{rodada}",
                        approval_gate=self.approval_gate,
                        event_bus=self.event_bus,
                        excluded_providers=excl,
                        min_tier=self.config.scheduler.reviewer_min_tier,
                    )
                except NoAvailableProviderError:
                    rev_res = await revisor.arun(
                        self.scheduler,
                        review_prompt,
                        contexto,
                        task_id=f"{step.id}:rev{rodada}",
                        approval_gate=self.approval_gate,
                        event_bus=self.event_bus,
                        min_tier=self.config.scheduler.reviewer_min_tier,
                    )
                aprovado, detalhe = self._parse_review_verdict(rev_res.output)
                try:
                    rev_json = extract_json(rev_res.output)
                    if isinstance(rev_json, dict) and "nota" in rev_json:
                        last_review_score = float(rev_json["nota"])
                except Exception:
                    last_review_score = 8.5 if aprovado else 4.0
                self._emit(
                    "revisao",
                    run_id=run_id,
                    passo=step.id,
                    revisor=revisor.name,
                    rodada=rodada,
                    aprovado=aprovado,
                    provider=rev_res.providers_used[-1] if rev_res.providers_used else "",
                )
                if aprovado:
                    break
                if rodada == 1:
                    approved_first_pass = False
                fix_res = await agente.arun(
                    self.scheduler,
                    f"{step.task}\n\nSua versão anterior:\n{saida}\n\nFeedback do revisor:\n{detalhe}\n\nCorrija.",
                    contexto,
                    task_id=f"{step.id}:fix{rodada}",
                    approval_gate=self.approval_gate,
                    event_bus=self.event_bus,
                    data_sensitivity=sensitivity,
                )
                saida = fix_res.output
                total_step_tokens += fix_res.total_tokens
                if fix_res.providers_used:
                    providers_used[step.id] = f"{fix_res.providers_used[-1]}/{fix_res.models_used[-1]}"

        if producer_provider:
            self.calibration.record_outcome(
                producer_provider,
                producer_model or "default",
                step.agent,
                approved_first_pass=approved_first_pass,
                review_score=last_review_score,
                first_attempt_tokens=first_attempt_tokens,
                total_tokens=total_step_tokens,
            )

        self.state_store.save_checkpoint(
            run_id,
            step.id,
            step.agent,
            "completed",
            output=saida,
            provider=producer_provider,
            model=producer_model,
            reviews=reviews_done,
        )
        self.active_tasks.pop(step.id, None)
        self._emit("fim", run_id=run_id, passo=step.id, agente=step.agent, provider=producer_provider)
        return saida

    async def _aconsolidar(
        self,
        objetivo: str,
        steps: List[Step],
        resultados: Dict[str, str],
        providers_used: Dict[str, str],
        failed_steps: Dict[str, str],
    ) -> str:
        partes = []
        for s in steps:
            if s.id in resultados:
                prov = providers_used.get(s.id, "desconhecido")
                partes.append(f"### {s.id} ({s.agent} via {prov}): {s.task}\n{resultados[s.id]}")
            elif s.id in failed_steps:
                partes.append(f"### {s.id} ({s.agent}): FALHOU — {failed_steps[s.id]}")

        prompt = (
            f"Objetivo: {objetivo}\n\nResultados dos agentes:\n" + "\n\n".join(partes) + "\n\n"
            "Produza a entrega final coesa, listando decisões, arquivos criados, pendências e qual provedor fez o quê. "
            "NUNCA invente resultados de tarefas que falharam."
        )
        txt, _, _ = await self._allm(
            "Você é o consolidador honesto: junta o trabalho dos agentes numa entrega final coesa.",
            prompt,
            max_tokens=3000,
            min_tier=self.config.scheduler.consolidator_min_tier,
            agent_name="consolidador",
        )
        return txt

    def _consolidar(self, objetivo: str, steps: List[Step], resultados: Dict[str, str]) -> str:
        partes = "\n\n".join(f"### {s.id} ({s.agent}): {s.task}\n{resultados[s.id]}" for s in steps)
        return self._llm(
            "Você é o consolidador: junta o trabalho dos agentes numa entrega final coesa.",
            f"Objetivo: {objetivo}\n\nResultados dos agentes:\n{partes}\n\n"
            "Produza a resposta final ao objetivo, sem repetir o processo, citando arquivos criados se houver.",
            max_tokens=3000,
        )

    async def aroute(self, tarefa: str) -> str:
        txt, _, _ = await self._allm(
            "Você é o roteador de um time de agentes de IA.",
            f"Agentes:\n{self._catalogo()}\n\nTarefa: {tarefa}\n\n"
            'Escolha o melhor agente. Responda APENAS com JSON: {"agente": "nome"}',
            agent_name="roteador",
        )
        r = extract_json(txt)
        nome = r.get("agente") if isinstance(r, dict) else None
        if nome not in self.agents:
            raise EvaOrchError(f"Roteador escolheu agente inválido: {nome}")
        return nome

    def route(self, tarefa: str) -> str:
        if self.scheduler is not None:
            return _run_coro_sync(self.aroute(tarefa))
        r = extract_json(
            self._llm(
                "Você é o roteador de um time de agentes de IA.",
                f"Agentes:\n{self._catalogo()}\n\nTarefa: {tarefa}\n\n"
                'Escolha o melhor agente. Responda APENAS com JSON: {"agente": "nome"}',
            )
        )
        nome = r.get("agente") if isinstance(r, dict) else None
        if nome not in self.agents:
            raise EvaOrchError(f"Roteador escolheu agente inválido: {nome}")
        return nome

    # ---------- modos de execução ----------
    async def arun(
        self,
        objetivo: str,
        mode: str = "plan",
        pipeline: Optional[List[str]] = None,
        *,
        dry_run: bool = False,
        auto_resume: bool = False,
        run_id: Optional[str] = None,
        resume_existing: bool = False,
    ) -> Dict[str, Any]:
        """Execução assíncrona completa com checkpoint, modo sombra e retomada automática."""
        if self.scheduler is None:
            return self._run_legacy(objetivo, mode=mode, pipeline=pipeline)

        self.log = []
        prontos: Dict[str, str] = {}
        providers_used: Dict[str, str] = {}
        failed_steps: Dict[str, str] = {}

        if resume_existing and run_id:
            saved = self.state_store.get_run(run_id)
            if not saved:
                raise EvaOrchError(f"Execução não encontrada para retomada: {run_id}")
            objetivo = saved["objetivo"]
            mode = saved["modo"]
            steps = [Step(**s) for s in saved["plano"]]
            prontos = dict(saved["resultados"])
            providers_used = dict(saved["providers_used"])
            for sid, cp in saved["checkpoints"].items():
                if cp["status"] == "completed" and cp["output"] is not None:
                    prontos[sid] = cp["output"]
            self.state_store.update_run(run_id, status="running", error="")
        else:
            if mode == "route":
                steps = [Step("s1", await self.aroute(objetivo), objetivo)]
            elif mode == "pipeline":
                if not pipeline:
                    raise EvaOrchError("Informe pipeline=[agente1, agente2, ...].")
                steps = [
                    Step(f"s{i}", n, objetivo, [f"s{i-1}"] if i > 1 else [])
                    for i, n in enumerate(pipeline, 1)
                ]
                self._validar(steps)
            elif mode == "plan":
                steps = await self.aplan(objetivo)
            else:
                raise EvaOrchError(f"Modo desconhecido: {mode}")

            simulation = self.simulate_plan(steps)
            if dry_run:
                return {
                    "objetivo": objetivo,
                    "modo": mode,
                    "dry_run": True,
                    "plano": [s.__dict__ for s in steps],
                    "simulacao": simulation,
                    "final": "(modo sombra: nenhuma API foi chamada para execução)",
                }

            run_id = self.state_store.create_run(objetivo, mode, [s.__dict__ for s in steps], run_id=run_id)
            if not simulation["fits_quota"]:
                self._emit("aviso_cota_plano", run_id=run_id, warnings=simulation["warnings"])

        assert run_id is not None
        self._emit("plano", run_id=run_id, passos=[f"{s.id}:{s.agent}" for s in steps])

        pendentes = {s.id: s for s in steps if s.id not in prontos}
        sem = asyncio.Semaphore(max(1, self.max_parallel))

        while pendentes:
            if run_id in self._cancelled_runs:
                self.state_store.update_run(run_id, status="cancelled", resultados=prontos, providers_used=providers_used)
                return {
                    "run_id": run_id,
                    "status": "cancelled",
                    "objetivo": objetivo,
                    "modo": mode,
                    "plano": [s.__dict__ for s in steps],
                    "resultados": prontos,
                    "providers_used": providers_used,
                    "final": "(execução cancelada pelo usuário)",
                    "log": self.log,
                }

            ondas = [s for s in pendentes.values() if all(d in prontos for d in s.depends_on)]
            if not ondas:
                raise EvaOrchError("Dependência circular ou dependência falhada bloqueou o plano.")

            async def _run_one(s: Step) -> Tuple[Step, str]:
                async with sem:
                    out = await self._aexecutar_passo(run_id, s, objetivo, prontos, providers_used)
                    return s, out

            try:
                wave_results = await asyncio.gather(*[_run_one(s) for s in ondas])
            except NoAvailableProviderError as exc:
                next_reset = exc.next_reset_at or (
                    self.quota_tracker.next_reset_at() if self.quota_tracker else None
                )
                self.state_store.update_run(
                    run_id,
                    status="paused_quota",
                    resultados=prontos,
                    providers_used=providers_used,
                    resume_after=next_reset,
                    error=str(exc),
                )
                self._emit(
                    "pausado_sem_cota",
                    run_id=run_id,
                    resume_after=next_reset.isoformat() if next_reset else None,
                    motivo=str(exc),
                )
                if auto_resume and next_reset is not None:
                    wait_sec = max(0.0, (next_reset - self.clock.now()).total_seconds()) + 1.0
                    self._emit("aguardando_renovacao", run_id=run_id, segundos=round(wait_sec, 1))
                    await self._sleep(wait_sec)
                    self.state_store.update_run(run_id, status="running", error="")
                    continue
                return {
                    "run_id": run_id,
                    "status": "paused_quota",
                    "objetivo": objetivo,
                    "modo": mode,
                    "plano": [s.__dict__ for s in steps],
                    "resultados": prontos,
                    "providers_used": providers_used,
                    "resume_after": next_reset.isoformat() if next_reset else None,
                    "final": (
                        f"Execução pausada por esgotamento de cotas (checkpoint salvo em {run_id}). "
                        f"Próxima renovação prevista: {next_reset.isoformat() if next_reset else 'indefinida'}."
                    ),
                    "log": self.log,
                }

            for s, out in wave_results:
                prontos[s.id] = out
                del pendentes[s.id]
            self.state_store.update_run(run_id, resultados=prontos, providers_used=providers_used)

        final = (
            prontos[steps[-1].id]
            if len(steps) == 1
            else await self._aconsolidar(objetivo, steps, prontos, providers_used, failed_steps)
        )
        self.state_store.update_run(
            run_id,
            status="completed",
            resultados=prontos,
            final=final,
            providers_used=providers_used,
        )
        registro = {
            "run_id": run_id,
            "status": "completed",
            "objetivo": objetivo,
            "modo": mode,
            "plano": [s.__dict__ for s in steps],
            "resultados": prontos,
            "providers_used": providers_used,
            "final": final,
            "log": self.log,
        }
        registro["arquivo_log"] = self._salvar(registro)
        return registro

    async def aresume(self, run_id: str, *, auto_resume: bool = False) -> Dict[str, Any]:
        return await self.arun("", run_id=run_id, resume_existing=True, auto_resume=auto_resume)

    def resume(self, run_id: str, *, auto_resume: bool = False) -> Dict[str, Any]:
        return _run_coro_sync(self.aresume(run_id, auto_resume=auto_resume))

    def _run_legacy(self, objetivo: str, mode: str = "plan", pipeline: Optional[List[str]] = None) -> Dict[str, Any]:
        self.log = []
        if mode == "route":
            steps = [Step("s1", self.route(objetivo), objetivo)]
        elif mode == "pipeline":
            if not pipeline:
                raise EvaOrchError("Informe pipeline=[agente1, agente2, ...].")
            steps = [
                Step(f"s{i}", n, objetivo, [f"s{i-1}"] if i > 1 else [])
                for i, n in enumerate(pipeline, 1)
            ]
            self._validar(steps)
        elif mode == "plan":
            steps = self.plan(objetivo)
        else:
            raise EvaOrchError(f"Modo desconhecido: {mode}")

        self._emit("plano", passos=[f"{s.id}:{s.agent}" for s in steps])
        resultados = self.execute(steps, objetivo)
        final = resultados[steps[-1].id] if len(steps) == 1 else self._consolidar(objetivo, steps, resultados)
        registro = {
            "objetivo": objetivo,
            "modo": mode,
            "plano": [s.__dict__ for s in steps],
            "resultados": resultados,
            "final": final,
            "log": self.log,
        }
        registro["arquivo_log"] = self._salvar(registro)
        return registro

    def run(
        self,
        objetivo: str,
        mode: str = "plan",
        pipeline: Optional[List[str]] = None,
        *,
        dry_run: bool = False,
        auto_resume: bool = False,
    ) -> Dict[str, Any]:
        if self.scheduler is None:
            return self._run_legacy(objetivo, mode=mode, pipeline=pipeline)
        return _run_coro_sync(
            self.arun(objetivo, mode=mode, pipeline=pipeline, dry_run=dry_run, auto_resume=auto_resume)
        )

    def _salvar(self, registro: Dict[str, Any]) -> str:
        pasta = Path(self.config.state_dir) / "runs"
        pasta.mkdir(parents=True, exist_ok=True)
        arq = pasta / ("run-" + time.strftime("%Y%m%d-%H%M%S") + "-" + str(int(time.time() * 1000) % 1000) + ".json")
        clean = redact_obj(registro) if self.config.policies.redact_secrets else registro
        arq.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(arq)

    # ---------- construção a partir de configuração ----------
    @classmethod
    def from_model_config(
        cls,
        cfg: EvaOrchConfig,
        *,
        providers: Optional[List[ProviderAdapter]] = None,
        clock: Optional[Clock] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        approval_callback: Optional[ApprovalCallback] = None,
        extra_tools: Optional[Dict[str, Tool]] = None,
        verbose: bool = True,
    ) -> "Orchestrator":
        disponiveis: Dict[str, Tool] = builtin_tools(cfg.workspace, policies=cfg.policies)
        if extra_tools:
            disponiveis.update(extra_tools)
        for mcp_cfg in cfg.mcp_servers:
            if not mcp_cfg.enabled:
                continue
            try:
                discovered = _run_coro_sync(MCPClient(mcp_cfg).discover_tools())
                disponiveis.update(discovered)
            except Exception:
                pass
        if cfg.tools_module:
            spec = importlib.util.spec_from_file_location("eva_orch_user_tools", cfg.tools_module)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                for v in vars(mod).values():
                    if isinstance(v, Tool):
                        disponiveis[v.name] = v

        agentes: List[Agent] = []
        for a in cfg.agents:
            try:
                tools = [disponiveis[n] for n in a.tools]
            except KeyError as e:
                raise EvaOrchError(f"Ferramenta desconhecida no agente {a.name}: {e}") from e
            agentes.append(
                Agent(
                    name=a.name,
                    description=a.description,
                    system=a.system,
                    model=a.model,
                    tools=tools,
                    max_tokens=a.max_tokens,
                    max_tool_rounds=a.max_tool_rounds,
                    reviewed_by=a.reviewed_by,
                    min_tier=a.min_tier,
                    preferred_providers=list(a.preferred_providers),
                    data_sensitivity=a.data_sensitivity,
                    timeout_seconds=a.timeout_seconds,
                    max_cost_usd=a.max_cost_usd,
                    strategy=a.strategy,
                )
            )

        eff_clock = clock or SystemClock()
        event_bus = EventBus(clock=eff_clock, redact=cfg.policies.redact_secrets)
        state_dir = Path(cfg.state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        def _on_alert(alert: Any) -> None:
            event_bus.emit("quota_alert", **alert.model_dump(mode="json"))

        def _on_decision(d: Any) -> None:
            event_bus.emit("routing_decision", **d.model_dump(mode="json"))

        def _on_timeline(ev: Dict[str, Any]) -> None:
            event_bus.emit("timeline", **ev)

        tracker = QuotaTracker(
            state_dir / "quota.db",
            providers=cfg.providers,
            clock=eff_clock,
            on_alert=_on_alert,
        )
        adapters = providers if providers is not None else [create_provider(p) for p in cfg.providers]
        scheduler = ProviderScheduler(
            adapters,
            tracker,
            config=cfg.scheduler,
            clock=eff_clock,
            sleep_fn=sleep_fn,
            on_decision=_on_decision,
            on_timeline=_on_timeline,
            free_mode=cfg.free_mode,
            paid_budget_usd=cfg.budget.paid_budget_usd,
        )
        store = StateStore(state_dir / "state.db", clock=eff_clock)
        return cls(
            agentes,
            workspace=cfg.workspace,
            max_parallel=cfg.max_parallel,
            max_review_rounds=cfg.max_review_rounds,
            verbose=verbose,
            scheduler=scheduler,
            quota_tracker=tracker,
            state_store=store,
            event_bus=event_bus,
            config=cfg,
            approval_callback=approval_callback,
            clock=eff_clock,
            sleep_fn=sleep_fn,
        )

    @classmethod
    def from_config(cls, caminho: str = "eva-orch.json", client: Any = None, **overrides: Any) -> "Orchestrator":
        raw = json.loads(Path(caminho).read_text(encoding="utf-8"))
        # Se tem seção 'providers' e não foi passado um client legado, usa o motor multi-provedor
        if raw.get("providers") and client is None:
            cfg = EvaOrchConfig.model_validate(raw)
            if "workspace" in overrides:
                cfg.workspace = overrides.pop("workspace")
            if "strategy" in overrides and overrides["strategy"]:
                cfg.scheduler.strategy = overrides.pop("strategy")
            return cls.from_model_config(cfg, **overrides)

        # Caminho legado v0.1
        workspace = overrides.pop("workspace", raw.get("workspace", "workspace"))
        disponiveis: Dict[str, Tool] = builtin_tools(workspace)
        modulo = raw.get("tools_module")
        if modulo:
            spec = importlib.util.spec_from_file_location("eva_orch_user_tools", modulo)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                for v in vars(mod).values():
                    if isinstance(v, Tool):
                        disponiveis[v.name] = v

        agentes = []
        for a in raw["agents"]:
            try:
                tools = [disponiveis[n] for n in a.get("tools", [])]
            except KeyError as e:
                raise EvaOrchError("Ferramenta desconhecida no agente " + a["name"] + ": " + str(e)) from e
            agentes.append(
                Agent(
                    name=a["name"],
                    description=a["description"],
                    system=a["system"],
                    model=a.get("model"),
                    tools=tools,
                    max_tokens=a.get("max_tokens", 2000),
                    reviewed_by=a.get("reviewed_by"),
                )
            )
        return cls(
            agentes,
            client=client,
            workspace=workspace,
            model=overrides.pop("model", raw.get("model", MODELO_PADRAO)),
            max_parallel=raw.get("max_parallel", 4),
            max_review_rounds=raw.get("max_review_rounds", 2),
            **overrides,
        )
