"""Provedor falso scriptável para testes 100% offline e modo demo."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from ..config import ModelConfig, ProviderConfig
from ..errors import (
    AuthError,
    ContentBlockedError,
    InvalidRequestError,
    OverloadedError,
    ProviderTimeoutError,
    QuotaExhaustedError,
    RateLimitedError,
)
from ..types import (
    CompletionRequest,
    CompletionResponse,
    ConfidenceLevel,
    ContentBlock,
    HealthStatus,
    ModelCapabilities,
    QuotaInfo,
    RateLimitInfo,
    StreamChunk,
    TextBlock,
    TokenUsage,
    ToolUseBlock,
    estimate_tokens_heuristic,
)
from .base import capabilities_from_config, register_provider


@dataclass
class FakeScriptStep:
    """Define o comportamento de uma chamada no FakeProvider."""

    text: Optional[str] = None
    tool_calls: List[ToolUseBlock] = field(default_factory=list)
    error: Optional[str] = None  # rate_limit | quota_exhausted | overloaded | auth | invalid | timeout | blocked
    retry_after: Optional[float] = None
    reset_at: Optional[datetime] = None
    latency_ms: float = 5.0
    sleep_seconds: float = 0.0
    input_tokens: int = 120
    output_tokens: int = 80
    rate_limit: Optional[RateLimitInfo] = None


HandlerFn = Callable[[CompletionRequest, int], FakeScriptStep]


class FakeProvider:
    """Adaptador falso determinístico e scriptável (zero chamadas de rede)."""

    provider_type = "fake"

    def __init__(
        self,
        config: ProviderConfig,
        *,
        script: Optional[List[FakeScriptStep]] = None,
        handler: Optional[HandlerFn] = None,
        healthy: bool = True,
        quota_info: Optional[QuotaInfo] = None,
    ) -> None:
        self.config = config
        self.name = config.name
        self.script: List[FakeScriptStep] = list(script or [])
        self.handler = handler
        self.healthy = healthy
        self._quota_info = quota_info
        self.calls: List[CompletionRequest] = []
        self._capabilities_override: Dict[str, ModelCapabilities] = {}
        self._call_index = 0

    def set_capabilities(self, model: str, caps: ModelCapabilities) -> None:
        self._capabilities_override[model] = caps

    def set_quota_info(self, info: QuotaInfo) -> None:
        self._quota_info = info

    def capabilities(self, model: str) -> ModelCapabilities:
        if model in self._capabilities_override:
            return self._capabilities_override[model]
        return capabilities_from_config(self.config, model)

    def _next_step(self, request: CompletionRequest) -> FakeScriptStep:
        idx = self._call_index
        self._call_index += 1
        if self.handler is not None:
            return self.handler(request, idx)
        if idx < len(self.script):
            return self.script[idx]
        return self._default_demo_step(request)

    def _default_demo_step(self, request: CompletionRequest) -> FakeScriptStep:
        """Comportamento padrão inteligente para rodar o modo --demo sem chaves."""
        sys_low = request.system.lower()
        if "planejador" in sys_low:
            import json
            import re

            prompt_txt = request.messages[-1].plain_text() if request.messages else ""
            found_agents = re.findall(r"^- ([A-Za-z0-9_\-]+):", prompt_txt, flags=re.MULTILINE)
            if found_agents:
                steps = []
                for idx, ag_name in enumerate(found_agents[:3], 1):
                    steps.append(
                        {
                            "id": f"s{idx}",
                            "agente": ag_name,
                            "tarefa": f"Executar etapa {idx} como {ag_name}",
                            "depends_on": [f"s{idx - 1}"] if idx > 1 else [],
                            "criterio_pronto": "Etapa concluída com clareza",
                            "estimativa_tokens": 600,
                        }
                    )
                plan = json.dumps(steps, ensure_ascii=False)
            else:
                plan = (
                    '[{"id":"s1","agente":"pesquisador","tarefa":"Levantar requisitos e arquitetura",'
                    '"depends_on":[],"criterio_pronto":"Requisitos claros","estimativa_tokens":600}]'
                )
            return FakeScriptStep(text=plan, input_tokens=220, output_tokens=160)
        if "roteador" in sys_low:
            return FakeScriptStep(text='{"agente": "programador"}', input_tokens=100, output_tokens=20)
        if "revisor" in sys_low:
            return FakeScriptStep(
                text='{"aprovado": true, "nota": 9, "resumo": "Entrega consistente.", "problemas": []}',
                input_tokens=180,
                output_tokens=60,
            )
        if "consolidador" in sys_low:
            return FakeScriptStep(
                text=f"Entrega consolidada com sucesso pelo provedor {self.name} ({request.model}).",
                input_tokens=300,
                output_tokens=140,
            )
        last_text = request.messages[-1].plain_text() if request.messages else ""
        return FakeScriptStep(
            text=f"[{self.name}/{request.model}] Concluído: {last_text[:120]}",
            input_tokens=max(50, estimate_tokens_heuristic(last_text)),
            output_tokens=90,
        )

    def _raise_if_error(self, step: FakeScriptStep) -> None:
        err = step.error
        if not err:
            return
        if err == "rate_limit":
            raise RateLimitedError(self.name, retry_after=step.retry_after)
        if err == "quota_exhausted":
            raise QuotaExhaustedError(self.name, reset_at=step.reset_at)
        if err == "overloaded":
            raise OverloadedError(self.name, retry_after=step.retry_after)
        if err == "auth":
            raise AuthError(self.name, "Chave inválida (simulado)")
        if err == "invalid":
            raise InvalidRequestError(self.name, "Payload inválido (simulado)")
        if err == "timeout":
            raise ProviderTimeoutError(self.name, "Timeout (simulado)")
        if err == "blocked":
            raise ContentBlockedError(self.name, "Bloqueado por filtro (simulado)")
        raise InvalidRequestError(self.name, f"Erro simulado desconhecido: {err}")

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        step = self._next_step(request)
        if step.sleep_seconds > 0:
            await asyncio.sleep(step.sleep_seconds)
        self._raise_if_error(step)

        blocks: List[ContentBlock] = []
        if step.text:
            blocks.append(TextBlock(text=step.text))
        for tc in step.tool_calls:
            blocks.append(tc)
        stop_reason = "tool_use" if step.tool_calls else "end_turn"
        return CompletionResponse(
            content=blocks,
            stop_reason=stop_reason,
            usage=TokenUsage(
                input_tokens=step.input_tokens,
                output_tokens=step.output_tokens,
                confidence=ConfidenceLevel.DA_API,
            ),
            model=request.model,
            provider=self.name,
            rate_limit=step.rate_limit,
            latency_ms=step.latency_ms,
            raw_id=f"fake-{self.name}-{self._call_index}",
        )

    async def stream(self, request: CompletionRequest) -> AsyncIterator[StreamChunk]:
        resp = await self.complete(request)
        txt = resp.text()
        if txt:
            mid = max(1, len(txt) // 2)
            yield StreamChunk(text_delta=txt[:mid])
            if mid < len(txt):
                yield StreamChunk(text_delta=txt[mid:])
        for tc in resp.tool_uses():
            yield StreamChunk(tool_use=tc)
        yield StreamChunk(finish_reason=resp.stop_reason, usage=resp.usage)

    async def count_tokens(self, request: CompletionRequest) -> tuple[int, ConfidenceLevel]:
        total = estimate_tokens_heuristic(request.system)
        for m in request.messages:
            total += estimate_tokens_heuristic(m.plain_text())
        return total, ConfidenceLevel.ESTIMADO

    async def get_quota_info(self, model: Optional[str] = None) -> QuotaInfo:
        if self._quota_info is not None:
            return self._quota_info
        return QuotaInfo(
            provider=self.name,
            model=model,
            confidence=ConfidenceLevel.ESTIMADO,
            source="fake",
        )

    async def health_check(self) -> HealthStatus:
        if not self.healthy:
            return HealthStatus(ok=False, status="indisponivel", message="Provedor falso offline")
        return HealthStatus(ok=True, status="saudavel", latency_ms=2.0, message="ok (simulado)")


def make_fake_provider(
    name: str,
    model_id: str = "fake-model",
    *,
    tier: str = "A",
    is_local: bool = False,
    camada: str | None = None,
    treina_com_seus_dados: str | None = None,
    cost_in: float = 1.0,
    cost_out: float = 3.0,
    script: Optional[List[FakeScriptStep]] = None,
    handler: Optional[HandlerFn] = None,
    **provider_kwargs: Any,
) -> FakeProvider:
    from ..types import DataSensitivity, QualityTier

    eff_camada = camada or ("local" if is_local else "paga")
    eff_treina = treina_com_seus_dados or ("falso" if is_local else "falso")
    sensitivities = provider_kwargs.pop(
        "allowed_sensitivities",
        [DataSensitivity.PUBLICO, DataSensitivity.INTERNO, DataSensitivity.CONFIDENCIAL]
        if is_local
        else [DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
    )
    cfg = ProviderConfig(
        name=name,
        type="fake",
        is_local=is_local,
        camada=eff_camada,  # type: ignore[arg-type]
        treina_com_seus_dados=eff_treina,  # type: ignore[arg-type]
        allowed_sensitivities=sensitivities,
        models=[
            ModelConfig(
                id=model_id,
                capabilities=ModelCapabilities(
                    tier=QualityTier(tier),
                    cost_input_per_1m=cost_in,
                    cost_output_per_1m=cost_out,
                    pricing_verified=False,
                    camada=eff_camada,  # type: ignore[arg-type]
                    treina_com_seus_dados=eff_treina,  # type: ignore[arg-type]
                ),
            )
        ],
        **provider_kwargs,
    )
    return FakeProvider(cfg, script=script, handler=handler)


@register_provider("fake")
def _build_fake(config: ProviderConfig) -> FakeProvider:
    return FakeProvider(config)
