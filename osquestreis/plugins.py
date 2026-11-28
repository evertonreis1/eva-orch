"""Sistema de plugins: provedores, ferramentas, agentes, estratégias e hooks de ciclo de vida."""
from __future__ import annotations

from importlib import metadata
from typing import Any, Callable, Dict, List

from .providers.base import register_provider
from .scheduler.scheduler import register_strategy

HookFn = Callable[[Dict[str, Any]], None]


class PluginManager:
    """Gerencia hooks de ciclo de vida e descoberta de plugins via entry_points."""

    def __init__(self) -> None:
        self._hooks: Dict[str, List[HookFn]] = {}

    def register_hook(self, event: str, fn: HookFn) -> None:
        self._hooks.setdefault(event, []).append(fn)

    def dispatch(self, event: str, payload: Dict[str, Any]) -> None:
        for fn in self._hooks.get(event, []):
            fn(payload)

    def discover_entry_points(self, group: str = "osquestreis.plugins") -> List[str]:
        loaded: List[str] = []
        try:
            eps = metadata.entry_points()
            selected = eps.select(group=group) if hasattr(eps, "select") else eps.get(group, [])  # type: ignore[arg-type]
            for ep in selected:
                plugin_fn = ep.load()
                if callable(plugin_fn):
                    plugin_fn(self)
                    loaded.append(ep.name)
        except Exception:
            pass
        return loaded


__all__ = ["PluginManager", "register_provider", "register_strategy"]
