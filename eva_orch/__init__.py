"""eva-orch: orquestrador multi-provedor de agentes de IA com rastreamento de cotas e painel web."""
from .agent import Agent, AgentRunResult
from .autodiscover import auto_discover_config, probe_ollama_models
from .calibration import CalibrationEngine, CanaryRecommendation, ModelCalibrationStats
from .config import EvaOrchConfig, FreeModeConfig, MCPServerConfig, ProviderConfig, QuotaWindowConfig, SchedulerConfig
from .defaults import build_default_config, build_demo_config, build_free_profile_config, default_agents_config
from .errors import (
    ApprovalDeniedError,
    AuthError,
    BudgetExceededError,
    ContentBlockedError,
    EvaOrchError,
    InvalidRequestError,
    NoAvailableProviderError,
    OverloadedError,
    ProviderError,
    ProviderTimeoutError,
    QualityDegradationError,
    QuotaExhaustedError,
    RateLimitedError,
)
from .events import EventBus
from .mcp_client import MCPClient
from .memory import StateStore
from .orchestrator import Orchestrator, Step
from .plugins import PluginManager
from .providers import (
    FakeProvider,
    FakeScriptStep,
    ProviderAdapter,
    create_provider,
    make_fake_provider,
    register_provider,
)
from .quota import Clock, FakeClock, QuotaTracker, SystemClock, UsageReconciler
from .scheduler import CircuitBreaker, CircuitState, ProviderScheduler, register_strategy
from .tools import Tool, builtin_tools, mcp_tool_adapter, tool
from .types import (
    CompletionRequest,
    CompletionResponse,
    ConfidenceLevel,
    DataSensitivity,
    Message,
    ModelCapabilities,
    QualityTier,
    Role,
    TaskRequirements,
    TokenUsage,
)

__all__ = [
    "Agent",
    "AgentRunResult",
    "Orchestrator",
    "Step",
    "Tool",
    "tool",
    "builtin_tools",
    "mcp_tool_adapter",
    "auto_discover_config",
    "probe_ollama_models",
    "CalibrationEngine",
    "CanaryRecommendation",
    "ModelCalibrationStats",
    "FreeModeConfig",
    "MCPServerConfig",
    "MCPClient",
    "UsageReconciler",
    "EvaOrchConfig",
    "ProviderConfig",
    "QuotaWindowConfig",
    "SchedulerConfig",
    "build_default_config",
    "build_demo_config",
    "build_free_profile_config",
    "default_agents_config",
    "ProviderAdapter",
    "FakeProvider",
    "FakeScriptStep",
    "make_fake_provider",
    "create_provider",
    "register_provider",
    "Clock",
    "SystemClock",
    "FakeClock",
    "QuotaTracker",
    "CircuitBreaker",
    "CircuitState",
    "ProviderScheduler",
    "register_strategy",
    "StateStore",
    "EventBus",
    "PluginManager",
    "CompletionRequest",
    "CompletionResponse",
    "ConfidenceLevel",
    "DataSensitivity",
    "Message",
    "ModelCapabilities",
    "QualityTier",
    "Role",
    "TaskRequirements",
    "TokenUsage",
    "EvaOrchError",
    "ProviderError",
    "RateLimitedError",
    "QuotaExhaustedError",
    "OverloadedError",
    "AuthError",
    "InvalidRequestError",
    "ProviderTimeoutError",
    "ContentBlockedError",
    "NoAvailableProviderError",
    "QualityDegradationError",
    "BudgetExceededError",
    "ApprovalDeniedError",
]
__version__ = "0.6.0"
