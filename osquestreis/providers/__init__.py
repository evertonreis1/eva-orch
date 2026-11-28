"""Adaptadores de provedores do osquestreis."""
from .anthropic_adapter import AnthropicAdapter
from .base import (
    ProviderAdapter,
    create_provider,
    get_provider_factory,
    list_registered_providers,
    register_provider,
)
from .fake import FakeProvider, FakeScriptStep, make_fake_provider
from .gemini_adapter import GeminiAdapter
from .ollama_adapter import OllamaAdapter
from .openai_adapter import OpenAIAdapter
from .openai_compat_adapter import OpenAICompatAdapter

__all__ = [
    "ProviderAdapter",
    "AnthropicAdapter",
    "OpenAIAdapter",
    "GeminiAdapter",
    "OllamaAdapter",
    "OpenAICompatAdapter",
    "FakeProvider",
    "FakeScriptStep",
    "make_fake_provider",
    "register_provider",
    "get_provider_factory",
    "list_registered_providers",
    "create_provider",
]
