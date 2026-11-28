"""Relógio injetável para testar janelas, renovações e rodízio sem esperar."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    """Protocolo de relógio injetável (UTC)."""

    def now(self) -> datetime:
        ...


class SystemClock:
    """Relógio real do sistema em UTC."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeClock:
    """Relógio determinístico para testes offline."""

    def __init__(self, start: datetime | None = None) -> None:
        if start is None:
            self._now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
        elif start.tzinfo is None:
            self._now = start.replace(tzinfo=timezone.utc)
        else:
            self._now = start.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float = 0.0, *, minutes: float = 0.0, hours: float = 0.0, days: float = 0.0) -> datetime:
        self._now = self._now + timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        return self._now

    def set(self, dt: datetime) -> datetime:
        self._now = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return self._now
