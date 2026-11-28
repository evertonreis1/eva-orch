"""Tipos neutros de mensagens, capacidades, uso, cotas e decisões."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field


class ConfidenceLevel(str, Enum):
    """Selo de confiança obrigatório em todo número de uso/cota exibido."""

    EXATO = "exato"
    DA_API = "da_api"
    ESTIMADO = "estimado"
    MANUAL = "manual"


class DataSensitivity(str, Enum):
    """Classificação de sensibilidade de dados de uma tarefa ou arquivo."""

    PUBLICO = "publico"
    INTERNO = "interno"
    CONFIDENCIAL = "confidencial"


class QualityTier(str, Enum):
    """Nível de qualidade de um modelo (A = mais forte, C = mais simples/rápido)."""

    A = "A"
    B = "B"
    C = "C"

    def rank(self) -> int:
        return {"A": 3, "B": 2, "C": 1}[self.value]

    def meets(self, minimum: "QualityTier") -> bool:
        return self.rank() >= minimum.rank()


class Role(str, Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class TextBlock(BaseModel):
    type: Literal["text"] = "text"
    text: str


class ImageBlock(BaseModel):
    type: Literal["image"] = "image"
    media_type: str = "image/png"
    data_base64: Optional[str] = None
    url: Optional[str] = None


class ToolUseBlock(BaseModel):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: Dict[str, Any] = Field(default_factory=dict)


class ToolResultBlock(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: str
    is_error: bool = False


ContentBlock = Union[TextBlock, ImageBlock, ToolUseBlock, ToolResultBlock]


class Message(BaseModel):
    role: Role
    content: List[ContentBlock] = Field(default_factory=list)

    @classmethod
    def text(cls, role: Role, content: str) -> "Message":
        return cls(role=role, content=[TextBlock(text=content)])

    def plain_text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock)).strip()


class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: Dict[str, Any] = Field(default_factory=dict)


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    confidence: ConfidenceLevel = ConfidenceLevel.ESTIMADO

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class RateLimitInfo(BaseModel):
    remaining_requests: Optional[int] = None
    limit_requests: Optional[int] = None
    remaining_tokens: Optional[int] = None
    limit_tokens: Optional[int] = None
    reset_requests_at: Optional[datetime] = None
    reset_tokens_at: Optional[datetime] = None
    confidence: ConfidenceLevel = ConfidenceLevel.DA_API


class CompletionRequest(BaseModel):
    model: str
    messages: List[Message]
    system: str = ""
    tools: List[ToolSpec] = Field(default_factory=list)
    max_tokens: int = 2000
    temperature: Optional[float] = None
    json_schema: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class CompletionResponse(BaseModel):
    content: List[ContentBlock] = Field(default_factory=list)
    stop_reason: str = "end_turn"
    usage: TokenUsage = Field(default_factory=TokenUsage)
    model: str = ""
    provider: str = ""
    rate_limit: Optional[RateLimitInfo] = None
    latency_ms: float = 0.0
    raw_id: Optional[str] = None

    def text(self) -> str:
        return "".join(b.text for b in self.content if isinstance(b, TextBlock)).strip()

    def tool_uses(self) -> List[ToolUseBlock]:
        return [b for b in self.content if isinstance(b, ToolUseBlock)]


class StreamChunk(BaseModel):
    text_delta: str = ""
    tool_use: Optional[ToolUseBlock] = None
    finish_reason: Optional[str] = None
    usage: Optional[TokenUsage] = None


class ModelCapabilities(BaseModel):
    context_window: int = 128_000
    supports_tools: bool = True
    supports_vision: bool = False
    supports_structured_output: bool = True
    supports_streaming: bool = True
    tier: QualityTier = QualityTier.B
    cost_input_per_1m: float = 0.0
    cost_output_per_1m: float = 0.0
    typical_latency_ms: float = 1500.0
    pricing_verified: bool = False  # True somente quando conferido na doc oficial
    camada: Literal["gratuita", "paga", "local"] = "paga"
    treina_com_seus_dados: Literal["verdadeiro", "falso", "desconhecido"] = "desconhecido"


class QuotaInfo(BaseModel):
    provider: str
    model: Optional[str] = None
    remaining_tokens: Optional[int] = None
    limit_tokens: Optional[int] = None
    remaining_requests: Optional[int] = None
    limit_requests: Optional[int] = None
    reset_at: Optional[datetime] = None
    confidence: ConfidenceLevel = ConfidenceLevel.ESTIMADO
    source: str = "local"


class HealthStatus(BaseModel):
    ok: bool
    status: Literal["saudavel", "degradado", "limitado", "indisponivel", "pausado"] = "saudavel"
    latency_ms: float = 0.0
    message: str = "ok"
    checked_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TaskRequirements(BaseModel):
    min_context_tokens: int = 0
    needs_tools: bool = False
    needs_vision: bool = False
    needs_structured_output: bool = False
    min_tier: QualityTier = QualityTier.C
    data_sensitivity: DataSensitivity = DataSensitivity.PUBLICO
    estimated_tokens: int = 1000
    agent_name: Optional[str] = None
    preferred_providers: List[str] = Field(default_factory=list)
    excluded_providers: List[str] = Field(default_factory=list)
    strategy_override: Optional[str] = None


class CandidateScore(BaseModel):
    provider: str
    model: str
    score: float
    eligible: bool = True
    rejection_reasons: List[str] = Field(default_factory=list)
    breakdown: Dict[str, float] = Field(default_factory=dict)
    reason: str = ""


class RoutingDecision(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    strategy: str
    agent_name: Optional[str] = None
    chosen_provider: Optional[str] = None
    chosen_model: Optional[str] = None
    candidates: List[CandidateScore] = Field(default_factory=list)
    reason: str = ""
    degraded: bool = False


def estimate_tokens_heuristic(text: str) -> int:
    """Estimativa conservadora (~4 caracteres por token) quando o provedor não oferece count_tokens."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)
