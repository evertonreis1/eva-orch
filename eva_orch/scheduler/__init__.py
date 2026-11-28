"""Módulo de agendamento inteligente de provedores, circuit breaker e failover."""
from .circuit_breaker import CircuitBreaker, CircuitState
from .scheduler import ProviderScheduler, register_strategy

__all__ = ["CircuitBreaker", "CircuitState", "ProviderScheduler", "register_strategy"]
