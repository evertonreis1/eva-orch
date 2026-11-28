"""Erros normalizados do osquestreis."""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional


class OsquestreisError(Exception):
    """Erro base do framework."""


class ProviderError(OsquestreisError):
    """Erro normalizado vindo de um adaptador de provedor."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        retryable: bool = False,
        status_code: Optional[int] = None,
    ) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.raw_message = message
        self.retryable = retryable
        self.status_code = status_code


class RateLimitedError(ProviderError):
    """Provedor retornou limite de taxa (HTTP 429)."""

    def __init__(
        self,
        provider: str,
        message: str = "Limite de taxa atingido",
        *,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(provider, message, retryable=True, status_code=429)
        self.retry_after = retry_after


class QuotaExhaustedError(ProviderError):
    """Cota do provedor/modelo esgotada até o próximo reset."""

    def __init__(
        self,
        provider: str,
        message: str = "Cota esgotada",
        *,
        reset_at: Optional[datetime] = None,
    ) -> None:
        super().__init__(provider, message, retryable=False, status_code=429)
        self.reset_at = reset_at


class OverloadedError(ProviderError):
    """Provedor temporariamente sobrecarregado (503/529)."""

    def __init__(
        self,
        provider: str,
        message: str = "Provedor sobrecarregado",
        *,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(provider, message, retryable=True, status_code=503)
        self.retry_after = retry_after


class AuthError(ProviderError):
    """Falha de autenticação ou permissão (401/403)."""

    def __init__(self, provider: str, message: str = "Erro de autenticação") -> None:
        super().__init__(provider, message, retryable=False, status_code=401)


class InvalidRequestError(ProviderError):
    """Requisição inválida para o provedor (400/422)."""

    def __init__(self, provider: str, message: str = "Requisição inválida") -> None:
        super().__init__(provider, message, retryable=False, status_code=400)


class ProviderTimeoutError(ProviderError):
    """Tempo limite excedido aguardando o provedor."""

    def __init__(self, provider: str, message: str = "Tempo limite excedido") -> None:
        super().__init__(provider, message, retryable=True, status_code=504)


class ContentBlockedError(ProviderError):
    """Conteúdo bloqueado por filtro de segurança do provedor."""

    def __init__(self, provider: str, message: str = "Conteúdo bloqueado") -> None:
        super().__init__(provider, message, retryable=False, status_code=400)


class NoAvailableProviderError(OsquestreisError):
    """Nenhum provedor elegível disponível no momento."""

    def __init__(
        self,
        message: str = "Nenhum provedor disponível",
        *,
        next_reset_at: Optional[datetime] = None,
        reasons: Optional[Dict[str, List[str]]] = None,
    ) -> None:
        super().__init__(message)
        self.next_reset_at = next_reset_at
        self.reasons = reasons or {}


class QualityDegradationError(OsquestreisError):
    """Restam apenas provedores abaixo do tier mínimo exigido."""

    def __init__(
        self,
        message: str,
        *,
        required_tier: str,
        available_tiers: List[str],
    ) -> None:
        super().__init__(message)
        self.required_tier = required_tier
        self.available_tiers = available_tiers


class BudgetExceededError(OsquestreisError):
    """Orçamento de chamadas, passos, tempo ou custo foi excedido."""


class ApprovalDeniedError(OsquestreisError):
    """Ação perigosa foi recusada pelo controle humano-no-circuito."""
