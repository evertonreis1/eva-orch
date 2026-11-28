"""Configuração validada por Pydantic (suporta v2 multi-provedor e legado v0.1)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .types import ConfidenceLevel, DataSensitivity, ModelCapabilities, QualityTier


class QuotaWindowConfig(BaseModel):
    """Definição de uma janela de cota para um provedor ou modelo."""

    name: str = "diaria"
    period: Literal["minute", "hour", "day", "week", "month", "custom"] = "day"
    duration_seconds: Optional[int] = None  # usado quando period == "custom"
    reset_hour: int = 0
    timezone: str = "UTC"
    token_limit: Optional[int] = None
    request_limit: Optional[int] = None
    cost_limit_usd: Optional[float] = None
    confidence: ConfidenceLevel = ConfidenceLevel.MANUAL
    verified: bool = False


class ModelConfig(BaseModel):
    id: str
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    quota_windows: List[QuotaWindowConfig] = Field(default_factory=list)


class ProviderConfig(BaseModel):
    name: str
    type: str  # anthropic | openai | gemini | ollama | openai_compat | fake
    enabled: bool = True
    api_key_env: Optional[str] = None
    keyring_service: Optional[str] = None
    base_url: Optional[str] = None
    is_local: bool = False
    camada: Literal["gratuita", "paga", "local"] = "paga"
    treina_com_seus_dados: Literal["verdadeiro", "falso", "desconhecido"] = "desconhecido"
    permite_varias_chaves: bool = False  # padrão False: proíbe múltiplas chaves do mesmo provedor sem opt-in
    allowed_sensitivities: List[DataSensitivity] = Field(
        default_factory=lambda: [DataSensitivity.PUBLICO, DataSensitivity.INTERNO]
    )
    max_concurrency: int = 4
    safety_reserve_pct: float = Field(default=10.0, ge=0.0, le=90.0)
    priority: int = 10  # menor = mais prioritário em prioridade-com-fallback
    weight: float = Field(default=1.0, gt=0.0)
    timeout_seconds: float = 60.0
    usage_endpoint: Optional[str] = None
    usage_poll_interval_seconds: int = 300
    models: List[ModelConfig] = Field(default_factory=list)
    quota_windows: List[QuotaWindowConfig] = Field(default_factory=list)
    extra: Dict[str, Any] = Field(default_factory=dict)

    def trains_on_user_data(self) -> bool:
        """Desconhecido conta como 'treina' por segurança (exceto modelos locais)."""
        if self.is_local or self.camada == "local":
            return False
        return self.treina_com_seus_dados != "falso"

    def resolve_api_key(self) -> Optional[str]:
        """Lê a chave de variável de ambiente ou keyring do sistema. Nunca logar o retorno."""
        if self.api_key_env:
            val = os.environ.get(self.api_key_env)
            if val:
                return val
        if self.keyring_service:
            try:
                import keyring

                return keyring.get_password(self.keyring_service, self.name)
            except Exception:
                return None
        return None


class SchedulerWeights(BaseModel):
    use_it_or_lose_it: float = 0.30
    burn_down: float = 0.18
    cost: float = 0.13
    latency: float = 0.08
    error_rate: float = 0.08
    quality: float = 0.06
    empirical_quality: float = 0.12
    affinity: float = 0.03
    rate_limit_headroom: float = 0.02


class TimeRotationSlot(BaseModel):
    provider: str
    duration_minutes: int = 60


class FreeModeConfig(BaseModel):
    """Configuração do modo gratuito (cadeia de camadas gratuitas + fallback local)."""

    enabled: bool = False
    fallback_chain: List[str] = Field(default_factory=list)
    on_exhausted: Literal["esperar-renovacao", "usar-local", "pausar-e-avisar"] = "esperar-renovacao"
    use_local_fallback: bool = True
    paid_confirmed: bool = False  # nunca migrar para pago sem confirmação explícita


class SchedulerConfig(BaseModel):
    strategy: Literal[
        "aproveitar-cota",
        "somente-gratuito",
        "gratuito-depois-pago",
        "rodizio-por-tempo",
        "rodizio-ponderado",
        "prioridade-com-fallback",
        "menor-custo",
        "melhor-qualidade",
        "fixo",
    ] = "aproveitar-cota"
    fixed_provider: Optional[str] = None
    weights: SchedulerWeights = Field(default_factory=SchedulerWeights)
    time_rotation: List[TimeRotationSlot] = Field(default_factory=list)
    allow_quality_degradation: bool = False
    planner_min_tier: QualityTier = QualityTier.A
    reviewer_min_tier: QualityTier = QualityTier.A
    consolidator_min_tier: QualityTier = QualityTier.B
    prefer_different_reviewer_provider: bool = True
    circuit_breaker_failures: int = 3
    circuit_breaker_recovery_seconds: float = 60.0
    max_retries_per_provider: int = 2


class AgentConfig(BaseModel):
    name: str
    description: str
    system: str
    model: Optional[str] = None
    preferred_providers: List[str] = Field(default_factory=list)
    min_tier: QualityTier = QualityTier.C
    tools: List[str] = Field(default_factory=list)
    max_tokens: int = 2000
    max_tool_rounds: int = 8
    timeout_seconds: float = 120.0
    max_cost_usd: Optional[float] = None
    data_sensitivity: DataSensitivity = DataSensitivity.PUBLICO
    reviewed_by: Optional[str] = None
    strategy: Optional[str] = None


class PoliciesConfig(BaseModel):
    approve_mode: Literal["auto", "confirmar-acoes-perigosas", "confirmar-tudo"] = (
        "confirmar-acoes-perigosas"
    )
    dangerous_tools: List[str] = Field(default_factory=lambda: ["run_python", "write_file"])
    sandbox_timeout_seconds: int = 30
    sandbox_memory_mb: int = 512
    sandbox_use_container: bool = False
    sandbox_network_enabled: bool = False
    redact_secrets: bool = True
    allow_multi_key_same_provider: bool = False  # opt-in explícito com aviso


class DashboardConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    token: Optional[str] = None
    webhook_url: Optional[str] = None
    desktop_notifications: bool = False


class MCPServerConfig(BaseModel):
    """Declaração de um servidor MCP (stdio ou HTTP JSON-RPC) no eva-orch.json."""

    name: str
    transport: Literal["stdio", "http"] = "http"
    url: Optional[str] = None
    command: List[str] = Field(default_factory=list)
    headers_env: Dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    dangerous: bool = False
    timeout_seconds: float = 30.0


class BudgetConfig(BaseModel):
    max_steps: int = 25
    max_calls: int = 100
    max_seconds: float = 1800.0
    max_cost_usd: Optional[float] = None
    paid_budget_usd: float = 0.0  # teto pago padrão zero (exige opt-in para camada paga no modo gratuito)
    max_replan_attempts: int = 1


class EvaOrchConfig(BaseModel):
    model: Optional[str] = None
    workspace: str = "workspace"
    state_dir: str = ".eva-orch"
    max_parallel: int = 4
    max_review_rounds: int = 2
    tools_module: Optional[str] = None
    providers: List[ProviderConfig] = Field(default_factory=list)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    free_mode: FreeModeConfig = Field(default_factory=FreeModeConfig)
    mcp_servers: List[MCPServerConfig] = Field(default_factory=list)
    agents: List[AgentConfig] = Field(default_factory=list)
    policies: PoliciesConfig = Field(default_factory=PoliciesConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)

    @field_validator("providers")
    @classmethod
    def _validate_providers_compliance(cls, v: List[ProviderConfig]) -> List[ProviderConfig]:
        names = [p.name for p in v]
        if len(names) != len(set(names)):
            raise ValueError("Nomes de provedores duplicados na configuração.")

        # Regra de conformidade: recusa múltiplas chaves/instâncias do mesmo provedor em nuvem
        # enquanto `permite_varias_chaves` for False.
        by_identity: Dict[str, List[ProviderConfig]] = {}
        for p in v:
            if p.is_local or p.type == "fake":
                continue
            ident = f"openai_compat:{(p.base_url or '').rstrip('/').lower()}" if p.type == "openai_compat" else p.type.lower()
            by_identity.setdefault(ident, []).append(p)

        for ident, group in by_identity.items():
            if len(group) > 1 and not all(p.permite_varias_chaves for p in group):
                offenders = ", ".join(p.name for p in group)
                raise ValueError(
                    f"Configuração recusada por conformidade: múltiplas entradas/chaves para o mesmo provedor "
                    f"'{ident}' ({offenders}) com 'permite_varias_chaves=false'. "
                    "O rodízio deve ser entre provedores diferentes. Ative 'permite_varias_chaves: true' "
                    "somente se você confirmou nos termos do provedor que projetos/chaves separados são permitidos."
                )
        return v

    @classmethod
    def from_file(cls, path: str | Path) -> "EvaOrchConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)

    def to_file(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
