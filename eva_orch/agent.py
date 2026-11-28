"""Agente especializado: suporta cliente legado e execução assíncrona multi-provedor."""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .events import EventBus
from .scheduler.scheduler import ProviderScheduler
from .security.policies import ApprovalGate, wrap_untrusted_content
from .tools import Tool
from .types import (
    CompletionRequest,
    DataSensitivity,
    Message,
    QualityTier,
    Role,
    RoutingDecision,
    TaskRequirements,
    ToolResultBlock,
    estimate_tokens_heuristic,
)
from .utils import text_of


@dataclass
class AgentRunResult:
    output: str
    providers_used: List[str] = field(default_factory=list)
    models_used: List[str] = field(default_factory=list)
    total_tokens: int = 0
    decisions: List[RoutingDecision] = field(default_factory=list)


@dataclass
class Agent:
    name: str
    description: str
    system: str
    model: Optional[str] = None
    tools: List[Tool] = field(default_factory=list)
    max_tokens: int = 2000
    max_tool_rounds: int = 8
    reviewed_by: Optional[str] = None
    min_tier: QualityTier = QualityTier.C
    preferred_providers: List[str] = field(default_factory=list)
    data_sensitivity: DataSensitivity = DataSensitivity.PUBLICO
    timeout_seconds: float = 120.0
    max_cost_usd: Optional[float] = None
    strategy: Optional[str] = None

    # ---------- modo legado síncrono (retrocompatível com v0.1) ----------
    def run(self, client: Any, default_model: str, task: str, context: str = "") -> str:
        conteudo = f"Contexto:\n{context}\n\nTarefa:\n{task}" if context else task
        messages: List[Dict[str, Any]] = [{"role": "user", "content": conteudo}]
        kwargs: Dict[str, Any] = {
            "model": self.model or default_model,
            "max_tokens": self.max_tokens,
            "system": self.system,
        }
        if self.tools:
            kwargs["tools"] = [t.spec() for t in self.tools]
        mapa = {t.name: t for t in self.tools}

        for _ in range(self.max_tool_rounds + 1):
            resp = client.messages.create(messages=messages, **kwargs)
            if getattr(resp, "stop_reason", None) != "tool_use":
                return text_of(resp)

            blocos: List[Dict[str, Any]] = []
            for b in resp.content:
                if b.type == "text":
                    blocos.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    blocos.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
            messages.append({"role": "assistant", "content": blocos})

            resultados: List[Dict[str, Any]] = []
            for b in resp.content:
                if b.type != "tool_use":
                    continue
                if b.name not in mapa:
                    saida, erro = f"Ferramenta não permitida para o agente {self.name}: {b.name}", True
                else:
                    try:
                        saida = str(mapa[b.name](**b.input))
                        erro = False
                    except Exception as e:
                        saida, erro = f"Erro ao executar {b.name}: {e}", True
                resultados.append(
                    {"type": "tool_result", "tool_use_id": b.id, "content": saida, "is_error": erro}
                )
            messages.append({"role": "user", "content": resultados})

        return "(limite de rodadas de ferramentas atingido)"

    # ---------- modo multi-provedor assíncrono com histórico neutro ----------
    async def arun(
        self,
        scheduler: ProviderScheduler,
        task: str,
        context: str = "",
        *,
        task_id: Optional[str] = None,
        approval_gate: Optional[ApprovalGate] = None,
        event_bus: Optional[EventBus] = None,
        excluded_providers: Optional[List[str]] = None,
        data_sensitivity: Optional[DataSensitivity] = None,
        min_tier: Optional[QualityTier] = None,
        json_schema: Optional[Dict[str, Any]] = None,
    ) -> AgentRunResult:
        conteudo = f"Contexto:\n{context}\n\nTarefa:\n{task}" if context else task
        history: List[Message] = [Message.text(Role.USER, conteudo)]
        tool_map = {t.name: t for t in self.tools}
        tool_specs = [t.to_spec() for t in self.tools]
        providers_used: List[str] = []
        models_used: List[str] = []
        decisions: List[RoutingDecision] = []
        total_tokens = 0

        eff_sensitivity = data_sensitivity or self.data_sensitivity
        eff_tier = min_tier or self.min_tier

        if event_bus:
            event_bus.emit("agent_started", agent=self.name, task_id=task_id, task=task[:160])

        for round_idx in range(self.max_tool_rounds + 1):
            est_tokens = estimate_tokens_heuristic(self.system) + sum(
                estimate_tokens_heuristic(m.plain_text()) for m in history
            ) + min(self.max_tokens, 500)

            reqs = TaskRequirements(
                min_context_tokens=est_tokens,
                needs_tools=bool(self.tools),
                needs_structured_output=json_schema is not None,
                min_tier=eff_tier,
                data_sensitivity=eff_sensitivity,
                estimated_tokens=est_tokens,
                agent_name=self.name,
                preferred_providers=list(self.preferred_providers),
                excluded_providers=list(excluded_providers or []),
                strategy_override=self.strategy,
            )

            def _build_req(model_id: str) -> CompletionRequest:
                return CompletionRequest(
                    model=model_id,
                    messages=list(history),
                    system=self.system,
                    tools=tool_specs,
                    max_tokens=self.max_tokens,
                    json_schema=json_schema,
                    metadata={"agent": self.name, "task_id": task_id, "round": round_idx},
                )

            if event_bus is not None:
                def _on_chunk(chunk: Any, prov_name: str, model_id: str) -> None:
                    if chunk.text_delta:
                        event_bus.emit(
                            "token_delta",
                            agent=self.name,
                            task_id=task_id,
                            provider=prov_name,
                            model=model_id,
                            delta=chunk.text_delta,
                        )

                resp, dec = await scheduler.stream_with_failover(
                    _build_req, reqs, task_id=task_id, on_chunk=_on_chunk
                )
            else:
                resp, dec = await scheduler.execute_with_failover(_build_req, reqs, task_id=task_id)
            decisions.append(dec)
            total_tokens += resp.usage.total_tokens
            if dec.chosen_provider and dec.chosen_provider not in providers_used:
                providers_used.append(dec.chosen_provider)
            if dec.chosen_model and dec.chosen_model not in models_used:
                models_used.append(dec.chosen_model)

            if event_bus:
                event_bus.emit(
                    "agent_call",
                    agent=self.name,
                    task_id=task_id,
                    provider=dec.chosen_provider,
                    model=dec.chosen_model,
                    tokens=resp.usage.total_tokens,
                    confidence=resp.usage.confidence.value,
                    reason=dec.reason,
                )

            # Preserva resposta no histórico neutro (permite troca transparente de provedor na próxima rodada)
            history.append(Message(role=Role.ASSISTANT, content=list(resp.content)))

            tool_uses = resp.tool_uses()
            if resp.stop_reason != "tool_use" or not tool_uses:
                if event_bus:
                    event_bus.emit(
                        "agent_finished",
                        agent=self.name,
                        task_id=task_id,
                        providers=providers_used,
                        tokens=total_tokens,
                    )
                return AgentRunResult(
                    output=resp.text(),
                    providers_used=providers_used,
                    models_used=models_used,
                    total_tokens=total_tokens,
                    decisions=decisions,
                )

            # Executa ferramentas respeitando allowlist, aprovação humana e anti-prompt-injection
            result_blocks: List[ToolResultBlock] = []
            for tc in tool_uses:
                if tc.name not in tool_map:
                    result_blocks.append(
                        ToolResultBlock(
                            tool_use_id=tc.id,
                            content=f"Ferramenta não permitida na allowlist de {self.name}: {tc.name}",
                            is_error=True,
                        )
                    )
                    continue
                try:
                    if approval_gate is not None:
                        approval_gate.check(tc.name, tc.input)
                    raw_out = tool_map[tc.name](**tc.input)
                    if inspect.isawaitable(raw_out):
                        raw_out = await raw_out
                    wrapped = wrap_untrusted_content(f"tool:{tc.name}", str(raw_out))
                    result_blocks.append(
                        ToolResultBlock(tool_use_id=tc.id, content=wrapped, is_error=False)
                    )
                    if event_bus:
                        event_bus.emit(
                            "agent_tool_call",
                            agent=self.name,
                            task_id=task_id,
                            tool=tc.name,
                            ok=True,
                        )
                except Exception as exc:
                    result_blocks.append(
                        ToolResultBlock(
                            tool_use_id=tc.id,
                            content=f"Erro ao executar {tc.name}: {exc}",
                            is_error=True,
                        )
                    )
                    if event_bus:
                        event_bus.emit(
                            "agent_tool_call",
                            agent=self.name,
                            task_id=task_id,
                            tool=tc.name,
                            ok=False,
                            error=str(exc),
                        )
            history.append(Message(role=Role.TOOL, content=list(result_blocks)))

        return AgentRunResult(
            output="(limite de rodadas de ferramentas atingido)",
            providers_used=providers_used,
            models_used=models_used,
            total_tokens=total_tokens,
            decisions=decisions,
        )
