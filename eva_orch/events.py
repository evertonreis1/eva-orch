"""Barramento de eventos em tempo real (SSE/WebSocket), redação automática e webhooks."""
from __future__ import annotations

import asyncio
import threading
from datetime import timezone
from typing import Any, Callable, Dict, List, Optional

from .quota.clock import Clock, SystemClock
from .security.redaction import redact_obj


class EventBus:
    """Distribui eventos da orquestração, do agendador e das cotas em tempo real."""

    def __init__(
        self,
        clock: Optional[Clock] = None,
        max_history: int = 500,
        redact: bool = True,
    ) -> None:
        self.clock: Clock = clock or SystemClock()
        self.max_history = max_history
        self.redact = redact
        self._lock = threading.RLock()
        self._history: List[Dict[str, Any]] = []
        self._sync_subs: List[Callable[[Dict[str, Any]], None]] = []
        self._async_queues: List[asyncio.Queue[Dict[str, Any]]] = []

    def subscribe_sync(self, fn: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._sync_subs.append(fn)

    def subscribe_async(self) -> asyncio.Queue[Dict[str, Any]]:
        q: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._async_queues.append(q)
        return q

    def unsubscribe_async(self, q: asyncio.Queue[Dict[str, Any]]) -> None:
        with self._lock:
            if q in self._async_queues:
                self._async_queues.remove(q)

    def emit(self, event_type: str, **payload: Any) -> Dict[str, Any]:
        ts = self.clock.now().astimezone(timezone.utc).isoformat()
        event: Dict[str, Any] = {"timestamp": ts, "type": event_type, **payload}
        if self.redact:
            event = redact_obj(event)
        with self._lock:
            self._history.append(event)
            if len(self._history) > self.max_history:
                self._history = self._history[-self.max_history :]
            subs = list(self._sync_subs)
            queues = list(self._async_queues)

        for fn in subs:
            try:
                fn(event)
            except Exception:
                pass
        for q in queues:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        return event

    def history(self, event_type: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            items = self._history if event_type is None else [e for e in self._history if e["type"] == event_type]
            return list(items[-limit:])
