"""Protocolo base dos adaptadores de provedores e registro extensível de plugins."""
from __future__ import annotations

from typing import AsyncIterator, Callable, Dict, Optional, Protocol, Type, runtime_checkable

from ..config import ProviderConfig
from ..types import (
    CompletionRequest,
    CompletionResponse,
    ConfidenceLevel,
    HealthStatus,
    ModelCapabilities,
    QuotaInfo,
    StreamChunk,
)


@runtime_checkable
class ProviderAdapter(Protocol):
    """Interface única para qualquer provedor de LLM."""

    name: str
    provider_type: str
    config: ProviderConfig

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        ...

    def stream(self, request: CompletionRequest) -> AsyncIterator[StreamChunk]:
        ...

    async def count_tokens(self, request: CompletionRequest) -> tuple[int, ConfidenceLevel]:
        ...

    def capabilities(self, model: str) -> ModelCapabilities:
        ...

    async def get_quota_info(self, model: Optional[str] = None) -> QuotaInfo:
        ...

    async def health_check(self) -> HealthStatus:
        ...


ProviderFactory = Callable[[ProviderConfig], ProviderAdapter]
_PROVIDER_REGISTRY: Dict[str, ProviderFactory] = {}


def register_provider(provider_type: str, factory: Optional[ProviderFactory] = None):
    """Registra um adaptador de provedor por tipo (usável como função ou decorator)."""

    def _decorator(fn: ProviderFactory) -> ProviderFactory:
        _PROVIDER_REGISTRY[provider_type.lower()] = fn
        return fn

    if factory is not None:
        return _decorator(factory)
    return _decorator


def get_provider_factory(provider_type: str) -> ProviderFactory:
    key = provider_type.lower()
    if key not in _PROVIDER_REGISTRY:
        raise ValueError(
            f"Tipo de provedor desconhecido: '{provider_type}'. "
            f"Disponíveis: {', '.join(sorted(_PROVIDER_REGISTRY))}"
        )
    return _PROVIDER_REGISTRY[key]


def list_registered_providers() -> list[str]:
    return sorted(_PROVIDER_REGISTRY.keys())


def create_provider(config: ProviderConfig) -> ProviderAdapter:
    factory = get_provider_factory(config.type)
    return factory(config)


def capabilities_from_config(config: ProviderConfig, model: str) -> ModelCapabilities:
    for m in config.models:
        if m.id == model:
            return m.capabilities
    if config.models:
        return config.models[0].capabilities
    return ModelCapabilities()


__all__ = [
    "ProviderAdapter",
    "ProviderFactory",
    "register_provider",
    "get_provider_factory",
    "list_registered_providers",
    "create_provider",
    "capabilities_from_config",
    "Type",
]
