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
    allowed_sensitivities: List[DataSensitivity] = Field(
        default_factory=lambda: [DataSensitivity.PUBLICO, DataSensitivity.INTERNO]
    )
    max_concurrency: int = 4
    safety_reserve_pct: float = Field(default=10.0, ge=0.0, le=90.0)
    priority: int = 10  # menor = mais prioritário em prioridade-com-fallback
    weight: float = Field(default=1.0, gt=0.0)
    timeout_seconds: float = 60.0
    models: List[ModelConfig] = Field(default_factory=list)
    quota_windows: List[QuotaWindowConfig] = Field(default_factory=list)
    extra: Dict[str, Any] = Field(default_factory=dict)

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
    use_it_or_lose_it: float = 0.35
    burn_down: float = 0.20
    cost: float = 0.15
    latency: float = 0.10
    error_rate: float = 0.10
    quality: float = 0.05
    affinity: float = 0.03
    rate_limit_headroom: float = 0.02


class TimeRotationSlot(BaseModel):
    provider: str
    duration_minutes: int = 60


class SchedulerConfig(BaseModel):
    strategy: Literal[
        "aproveitar-cota",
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


class BudgetConfig(BaseModel):
    max_steps: int = 25
    max_calls: int = 100
    max_seconds: float = 1800.0
    max_cost_usd: Optional[float] = None
    max_replan_attempts: int = 1


class OsquestreisConfig(BaseModel):
    model: Optional[str] = None
    workspace: str = "workspace"
    state_dir: str = ".osquestreis"
    max_parallel: int = 4
    max_review_rounds: int = 2
    tools_module: Optional[str] = None
    providers: List[ProviderConfig] = Field(default_factory=list)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    agents: List[AgentConfig] = Field(default_factory=list)
    policies: PoliciesConfig = Field(default_factory=PoliciesConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)

    @field_validator("providers")
    @classmethod
    def _unique_provider_names(cls, v: List[ProviderConfig]) -> List[ProviderConfig]:
        names = [p.name for p in v]
        if len(names) != len(set(names)):
            raise ValueError("Nomes de provedores duplicados na configuração.")
        return v

    @classmethod
    def from_file(cls, path: str | Path) -> "OsquestreisConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(raw)

    def to_file(self, path: str | Path) -> None:
        Path(path).write_text(
            json.dumps(self.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
