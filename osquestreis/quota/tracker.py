"""Rastreador de uso, cotas, janelas, reconciliação e alertas persistido em SQLite."""
from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from ..config import ProviderConfig, QuotaWindowConfig
from ..types import ConfidenceLevel, RateLimitInfo, TokenUsage
from .clock import Clock, SystemClock

_CONFIDENCE_RANK = {
    ConfidenceLevel.MANUAL: 1,
    ConfidenceLevel.ESTIMADO: 2,
    ConfidenceLevel.DA_API: 3,
    ConfidenceLevel.EXATO: 4,
}


class WindowStatus(BaseModel):
    provider: str
    model: Optional[str] = None
    window_name: str
    period: str
    window_start: datetime
    window_end: datetime
    seconds_to_reset: float
    used_tokens: int = 0
    limit_tokens: Optional[int] = None
    usable_limit_tokens: Optional[int] = None
    remaining_tokens: Optional[int] = None
    usable_remaining_tokens: Optional[int] = None
    used_requests: int = 0
    limit_requests: Optional[int] = None
    used_cost_usd: float = 0.0
    limit_cost_usd: Optional[float] = None
    safety_reserve_pct: float = 10.0
    used_pct: float = 0.0
    elapsed_pct: float = 0.0
    burn_rate_ratio: float = 0.0  # >1 queimando acima do ideal; <1 abaixo
    projection: str = "sem limite configurado"
    confidence: ConfidenceLevel = ConfidenceLevel.ESTIMADO
    exhausted: bool = False


class QuotaAlert(BaseModel):
    timestamp: datetime
    provider: str
    window_name: str
    threshold_pct: int
    used_pct: float
    message: str


class ReconciliationRecord(BaseModel):
    timestamp: datetime
    provider: str
    window_name: str
    local_tokens: int
    authoritative_tokens: int
    deviation_tokens: int
    source: str
    confidence: ConfidenceLevel


def compute_window_bounds(cfg: QuotaWindowConfig, now_utc: datetime) -> Tuple[datetime, datetime]:
    """Calcula [inicio, fim) da janela atual em UTC respeitando período, reset_hour e fuso."""
    tz: tzinfo
    try:
        tz = ZoneInfo(cfg.timezone)
    except (ZoneInfoNotFoundError, KeyError):
        tz = timezone.utc

    local_now = now_utc.astimezone(tz)

    if cfg.period == "minute":
        start = local_now.replace(second=0, microsecond=0)
        end = start + timedelta(minutes=1)
    elif cfg.period == "hour":
        start = local_now.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
    elif cfg.period == "day":
        anchor = local_now.replace(hour=cfg.reset_hour % 24, minute=0, second=0, microsecond=0)
        start = anchor if local_now >= anchor else anchor - timedelta(days=1)
        end = start + timedelta(days=1)
    elif cfg.period == "week":
        monday = (local_now - timedelta(days=local_now.weekday())).replace(
            hour=cfg.reset_hour % 24, minute=0, second=0, microsecond=0
        )
        start = monday if local_now >= monday else monday - timedelta(days=7)
        end = start + timedelta(days=7)
    elif cfg.period == "month":
        first = local_now.replace(day=1, hour=cfg.reset_hour % 24, minute=0, second=0, microsecond=0)
        start = first if local_now >= first else (first - timedelta(days=1)).replace(day=1)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    else:  # custom
        dur = max(60, int(cfg.duration_seconds or 3600))
        epoch = int(now_utc.timestamp())
        start_ts = (epoch // dur) * dur
        start = datetime.fromtimestamp(start_ts, tz=timezone.utc)
        end = datetime.fromtimestamp(start_ts + dur, tz=timezone.utc)
        return start, end

    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


class QuotaTracker:
    """Persiste e reconcilia consumo e cotas por provedor/modelo/janela em SQLite."""

    ALERT_THRESHOLDS = (70, 85, 95)

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        providers: Optional[List[ProviderConfig]] = None,
        clock: Optional[Clock] = None,
        on_alert: Optional[Callable[[QuotaAlert], None]] = None,
    ) -> None:
        self.db_path = str(db_path)
        self.clock: Clock = clock or SystemClock()
        self.on_alert = on_alert
        self._lock = threading.RLock()
        self._providers: Dict[str, ProviderConfig] = {p.name: p for p in (providers or [])}
        self._rate_limits: Dict[str, RateLimitInfo] = {}
        self._exhausted_until: Dict[str, datetime] = {}
        self._reconciled_used: Dict[Tuple[str, str, str], Tuple[int, ConfidenceLevel]] = {}
        self._reservations: Dict[str, Tuple[str, int]] = {}  # reservation_id -> (provider, reserved_tokens)

        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    agent TEXT,
                    task_id TEXT,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    latency_ms REAL NOT NULL,
                    success INTEGER NOT NULL,
                    confidence TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_usage_provider_ts ON usage_events(provider, ts);

                CREATE TABLE IF NOT EXISTS reconciliations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    provider TEXT NOT NULL,
                    window_name TEXT NOT NULL,
                    local_tokens INTEGER NOT NULL,
                    authoritative_tokens INTEGER NOT NULL,
                    deviation_tokens INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    confidence TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    provider TEXT NOT NULL,
                    window_name TEXT NOT NULL,
                    window_start TEXT NOT NULL,
                    threshold_pct INTEGER NOT NULL,
                    used_pct REAL NOT NULL,
                    message TEXT NOT NULL,
                    UNIQUE(provider, window_name, window_start, threshold_pct)
                );
                """
            )
            self._conn.commit()

    def register_provider(self, config: ProviderConfig) -> None:
        with self._lock:
            self._providers[config.name] = config

    def update_window_limit(
        self,
        provider: str,
        window_name: str,
        *,
        token_limit: Optional[int] = None,
        request_limit: Optional[int] = None,
        cost_limit_usd: Optional[float] = None,
        confidence: Optional[ConfidenceLevel] = None,
    ) -> None:
        with self._lock:
            cfg = self._providers.get(provider)
            if not cfg:
                raise KeyError(f"Provedor desconhecido: {provider}")
            for w in cfg.quota_windows:
                if w.name == window_name:
                    if token_limit is not None:
                        w.token_limit = token_limit
                    if request_limit is not None:
                        w.request_limit = request_limit
                    if cost_limit_usd is not None:
                        w.cost_limit_usd = cost_limit_usd
                    if confidence is not None:
                        w.confidence = confidence
                    return
            cfg.quota_windows.append(
                QuotaWindowConfig(
                    name=window_name,
                    token_limit=token_limit,
                    request_limit=request_limit,
                    cost_limit_usd=cost_limit_usd,
                    confidence=confidence or ConfidenceLevel.MANUAL,
                )
            )

    def _estimate_cost(self, provider: str, model: str, usage: TokenUsage) -> float:
        cfg = self._providers.get(provider)
        if not cfg:
            return 0.0
        for m in cfg.models:
            if m.id == model:
                return (
                    (usage.input_tokens / 1_000_000.0) * m.capabilities.cost_input_per_1m
                    + (usage.output_tokens / 1_000_000.0) * m.capabilities.cost_output_per_1m
                )
        return 0.0

    def record_usage(
        self,
        provider: str,
        model: str,
        usage: TokenUsage,
        *,
        agent: Optional[str] = None,
        task_id: Optional[str] = None,
        latency_ms: float = 0.0,
        success: bool = True,
        rate_limit: Optional[RateLimitInfo] = None,
    ) -> List[QuotaAlert]:
        now = self.clock.now()
        cost = self._estimate_cost(provider, model, usage)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO usage_events
                (ts, provider, model, agent, task_id, input_tokens, output_tokens, cost_usd, latency_ms, success, confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now.timestamp(),
                    provider,
                    model,
                    agent,
                    task_id,
                    usage.input_tokens,
                    usage.output_tokens,
                    cost,
                    latency_ms,
                    1 if success else 0,
                    usage.confidence.value,
                ),
            )
            self._conn.commit()
            if rate_limit is not None:
                self._rate_limits[provider] = rate_limit
                if rate_limit.limit_tokens and rate_limit.remaining_tokens is not None:
                    self.reconcile(
                        provider=provider,
                        window_name=self._primary_window_name(provider),
                        authoritative_used_tokens=max(
                            0, rate_limit.limit_tokens - rate_limit.remaining_tokens
                        ),
                        source="api-headers",
                        confidence=ConfidenceLevel.DA_API,
                    )
            return self._check_alerts(provider)

    def _primary_window_name(self, provider: str) -> str:
        cfg = self._providers.get(provider)
        if cfg and cfg.quota_windows:
            return cfg.quota_windows[0].name
        return "diaria"

    def mark_exhausted(self, provider: str, reset_at: Optional[datetime] = None) -> None:
        now = self.clock.now()
        with self._lock:
            if reset_at is None:
                statuses = self.get_provider_windows(provider)
                if statuses:
                    reset_at = min(s.window_end for s in statuses)
                else:
                    reset_at = now + timedelta(minutes=15)
            self._exhausted_until[provider] = reset_at

    def is_exhausted(self, provider: str) -> bool:
        now = self.clock.now()
        with self._lock:
            until = self._exhausted_until.get(provider)
            if until is not None:
                if now < until:
                    return True
                del self._exhausted_until[provider]
            for ws in self.get_provider_windows(provider):
                if ws.exhausted:
                    return True
            return False

    def reconcile(
        self,
        provider: str,
        window_name: str,
        authoritative_used_tokens: int,
        *,
        source: str,
        confidence: ConfidenceLevel = ConfidenceLevel.DA_API,
    ) -> Optional[ReconciliationRecord]:
        """Reconcilia a contagem local quando uma fonte mais confiável chega."""
        now = self.clock.now()
        with self._lock:
            statuses = self.get_provider_windows(provider)
            target = next((s for s in statuses if s.window_name == window_name), None)
            if target is None:
                return None
            key = (provider, window_name, target.window_start.isoformat())
            prev_conf = self._reconciled_used.get(key, (0, target.confidence))[1]
            if _CONFIDENCE_RANK[confidence] < _CONFIDENCE_RANK[prev_conf]:
                return None

            local_tokens = target.used_tokens
            deviation = authoritative_used_tokens - local_tokens
            self._reconciled_used[key] = (authoritative_used_tokens, confidence)
            self._conn.execute(
                """
                INSERT INTO reconciliations
                (ts, provider, window_name, local_tokens, authoritative_tokens, deviation_tokens, source, confidence)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now.timestamp(),
                    provider,
                    window_name,
                    local_tokens,
                    authoritative_used_tokens,
                    deviation,
                    source,
                    confidence.value,
                ),
            )
            self._conn.commit()
            return ReconciliationRecord(
                timestamp=now,
                provider=provider,
                window_name=window_name,
                local_tokens=local_tokens,
                authoritative_tokens=authoritative_used_tokens,
                deviation_tokens=deviation,
                source=source,
                confidence=confidence,
            )

    def get_reconciliations(self, provider: Optional[str] = None) -> List[ReconciliationRecord]:
        with self._lock:
            if provider:
                rows = self._conn.execute(
                    "SELECT * FROM reconciliations WHERE provider = ? ORDER BY ts DESC", (provider,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM reconciliations ORDER BY ts DESC").fetchall()
            return [
                ReconciliationRecord(
                    timestamp=datetime.fromtimestamp(r["ts"], tz=timezone.utc),
                    provider=r["provider"],
                    window_name=r["window_name"],
                    local_tokens=r["local_tokens"],
                    authoritative_tokens=r["authoritative_tokens"],
                    deviation_tokens=r["deviation_tokens"],
                    source=r["source"],
                    confidence=ConfidenceLevel(r["confidence"]),
                )
                for r in rows
            ]

    def get_provider_windows(self, provider: str) -> List[WindowStatus]:
        now = self.clock.now()
        with self._lock:
            cfg = self._providers.get(provider)
            if not cfg:
                return []
            windows = cfg.quota_windows or [
                QuotaWindowConfig(name="diaria", period="day", confidence=ConfidenceLevel.ESTIMADO)
            ]
            out: List[WindowStatus] = []
            for w in windows:
                start, end = compute_window_bounds(w, now)
                row = self._conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(input_tokens + output_tokens), 0) AS toks,
                        COUNT(*) AS reqs,
                        COALESCE(SUM(cost_usd), 0.0) AS cost
                    FROM usage_events
                    WHERE provider = ? AND ts >= ? AND ts < ?
                    """,
                    (provider, start.timestamp(), end.timestamp()),
                ).fetchone()
                used_tokens = int(row["toks"])
                used_requests = int(row["reqs"])
                used_cost = float(row["cost"])
                conf = w.confidence

                rec_key = (provider, w.name, start.isoformat())
                if rec_key in self._reconciled_used:
                    rec_toks, rec_conf = self._reconciled_used[rec_key]
                    used_tokens = max(used_tokens, rec_toks)
                    conf = rec_conf

                total_dur = max(1.0, (end - start).total_seconds())
                elapsed = max(0.0, (now - start).total_seconds())
                remaining_sec = max(0.0, (end - now).total_seconds())
                elapsed_pct = min(100.0, (elapsed / total_dur) * 100.0)

                reserve_factor = max(0.0, 1.0 - (cfg.safety_reserve_pct / 100.0))
                usable_limit = int(w.token_limit * reserve_factor) if w.token_limit is not None else None
                remaining_tokens = max(0, w.token_limit - used_tokens) if w.token_limit is not None else None
                usable_remaining = max(0, usable_limit - used_tokens) if usable_limit is not None else None

                used_pct = 0.0
                if w.token_limit and w.token_limit > 0:
                    used_pct = min(100.0, (used_tokens / w.token_limit) * 100.0)
                elif w.request_limit and w.request_limit > 0:
                    used_pct = min(100.0, (used_requests / w.request_limit) * 100.0)
                elif w.cost_limit_usd and w.cost_limit_usd > 0:
                    used_pct = min(100.0, (used_cost / w.cost_limit_usd) * 100.0)

                # Burn-rate e projeção
                if elapsed > 1.0 and w.token_limit and w.token_limit > 0:
                    ideal_used = w.token_limit * (elapsed / total_dur)
                    burn_ratio = used_tokens / max(1.0, ideal_used)
                    rate_per_sec = used_tokens / elapsed
                    if rate_per_sec > 0 and remaining_tokens is not None:
                        projected_end_used = used_tokens + rate_per_sec * remaining_sec
                        if projected_end_used >= w.token_limit:
                            secs_to_deplete = remaining_tokens / rate_per_sec
                            projection = f"no ritmo atual esgota em {_format_duration(secs_to_deplete)}"
                        else:
                            leftover_pct = max(0.0, (1.0 - projected_end_used / w.token_limit) * 100.0)
                            projection = f"vai sobrar {leftover_pct:.1f}% se nada mudar"
                    else:
                        projection = "sem consumo ainda nesta janela"
                else:
                    burn_ratio = 0.0
                    projection = (
                        "sem limite configurado"
                        if w.token_limit is None and w.request_limit is None
                        else "aguardando dados de ritmo"
                    )

                exhausted = False
                if usable_remaining is not None and usable_remaining <= 0:
                    exhausted = True
                if w.request_limit is not None:
                    usable_req = int(w.request_limit * reserve_factor)
                    if used_requests >= usable_req:
                        exhausted = True
                if w.cost_limit_usd is not None:
                    usable_cost = w.cost_limit_usd * reserve_factor
                    if used_cost >= usable_cost:
                        exhausted = True
                until = self._exhausted_until.get(provider)
                if until is not None and now < until:
                    exhausted = True

                out.append(
                    WindowStatus(
                        provider=provider,
                        window_name=w.name,
                        period=w.period,
                        window_start=start,
                        window_end=end,
                        seconds_to_reset=remaining_sec,
                        used_tokens=used_tokens,
                        limit_tokens=w.token_limit,
                        usable_limit_tokens=usable_limit,
                        remaining_tokens=remaining_tokens,
                        usable_remaining_tokens=usable_remaining,
                        used_requests=used_requests,
                        limit_requests=w.request_limit,
                        used_cost_usd=round(used_cost, 6),
                        limit_cost_usd=w.cost_limit_usd,
                        safety_reserve_pct=cfg.safety_reserve_pct,
                        used_pct=round(used_pct, 2),
                        elapsed_pct=round(elapsed_pct, 2),
                        burn_rate_ratio=round(burn_ratio, 3),
                        projection=projection,
                        confidence=conf,
                        exhausted=exhausted,
                    )
                )
            return out

    def _reserved_tokens_for(self, provider: str) -> int:
        return sum(toks for prov, toks in self._reservations.values() if prov == provider)

    def try_reserve(self, provider: str, estimated_tokens: int) -> Optional[str]:
        """Reserva atomicamente tokens estimados antes da chamada para evitar gasto duplo sob concorrência."""
        with self._lock:
            ok, _ = self.has_headroom(provider, estimated_tokens)
            if not ok:
                return None
            rid = uuid.uuid4().hex
            self._reservations[rid] = (provider, max(0, estimated_tokens))
            return rid

    def release_reservation(self, reservation_id: Optional[str]) -> None:
        if not reservation_id:
            return
        with self._lock:
            self._reservations.pop(reservation_id, None)

    def has_headroom(self, provider: str, estimated_tokens: int = 0) -> Tuple[bool, Optional[str]]:
        """Verifica se há folga acima da reserva de segurança em todas as janelas (considerando reservas ativas)."""
        now = self.clock.now()
        with self._lock:
            until = self._exhausted_until.get(provider)
            if until is not None:
                if now < until:
                    return False, f"cota esgotada até {until.isoformat()}"
                del self._exhausted_until[provider]
            in_flight = self._reserved_tokens_for(provider)
            needed = estimated_tokens + in_flight
            for ws in self.get_provider_windows(provider):
                if ws.exhausted:
                    return False, f"janela '{ws.window_name}' atingiu a reserva de segurança ({ws.used_pct:.1f}%)"
                if ws.usable_remaining_tokens is not None and needed > ws.usable_remaining_tokens:
                    return (
                        False,
                        f"janela '{ws.window_name}' sem folga ({ws.usable_remaining_tokens} < {needed} tokens c/ reservas)",
                    )
            return True, None

    def total_paid_cost_usd(self) -> float:
        """Retorna o custo acumulado em provedores de camada paga."""
        with self._lock:
            paid_names = [p.name for p in self._providers.values() if p.camada == "paga"]
            if not paid_names:
                return 0.0
            placeholders = ",".join("?" for _ in paid_names)
            row = self._conn.execute(
                f"SELECT COALESCE(SUM(cost_usd), 0.0) AS c FROM usage_events WHERE provider IN ({placeholders})",
                paid_names,
            ).fetchone()
            return float(row["c"]) if row else 0.0

    def free_quota_summary(self) -> Dict[str, object]:
        """Resumo de cotas gratuitas (diária, mensal, % aproveitada hoje e próxima renovação)."""
        with self._lock:
            free_providers = [p for p in self._providers.values() if p.camada == "gratuita"]
            daily_used = 0
            daily_limit = 0
            monthly_used = 0
            monthly_limit = 0
            items = []
            for p in free_providers:
                wins = self.get_provider_windows(p.name)
                for ws in wins:
                    if ws.limit_tokens:
                        if ws.period in ("minute", "hour", "day"):
                            daily_used += ws.used_tokens
                            daily_limit += ws.limit_tokens
                        elif ws.period in ("week", "month"):
                            monthly_used += ws.used_tokens
                            monthly_limit += ws.limit_tokens
                items.append(
                    {
                        "provider": p.name,
                        "treina_com_seus_dados": p.treina_com_seus_dados,
                        "windows": [w.model_dump(mode="json") for w in wins],
                    }
                )
            pct_today = round((daily_used / daily_limit) * 100.0, 2) if daily_limit > 0 else 0.0
            nxt = self.next_reset_at([p.name for p in free_providers])
            return {
                "daily_used_tokens": daily_used,
                "daily_limit_tokens": daily_limit,
                "daily_remaining_tokens": max(0, daily_limit - daily_used),
                "daily_utilization_pct": pct_today,
                "monthly_used_tokens": monthly_used,
                "monthly_limit_tokens": monthly_limit,
                "next_reset_at": nxt.isoformat() if nxt else None,
                "confidence": ConfidenceLevel.ESTIMADO.value,
                "providers": items,
            }

    def next_reset_at(self, providers: Optional[List[str]] = None) -> Optional[datetime]:
        """Retorna o horário mais próximo de renovação de cota entre os provedores informados."""
        now = self.clock.now()
        candidates: List[datetime] = []
        with self._lock:
            names = providers or list(self._providers.keys())
            for name in names:
                until = self._exhausted_until.get(name)
                if until is not None and until > now:
                    candidates.append(until)
                for ws in self.get_provider_windows(name):
                    if ws.window_end > now:
                        candidates.append(ws.window_end)
        return min(candidates) if candidates else None

    def get_rate_limit(self, provider: str) -> Optional[RateLimitInfo]:
        with self._lock:
            return self._rate_limits.get(provider)

    def get_recent_stats(self, provider: str, window_seconds: float = 3600.0) -> Dict[str, float]:
        cutoff = (self.clock.now() - timedelta(seconds=window_seconds)).timestamp()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS calls,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency,
                    COALESCE(SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0) AS errors,
                    COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS total_tokens
                FROM usage_events
                WHERE provider = ? AND ts >= ?
                """,
                (provider, cutoff),
            ).fetchone()
            calls = int(row["calls"])
            errors = int(row["errors"])
            return {
                "calls": float(calls),
                "avg_latency_ms": round(float(row["avg_latency"]), 2),
                "error_rate": round(errors / calls, 4) if calls > 0 else 0.0,
                "cost_usd": round(float(row["cost_usd"]), 6),
                "total_tokens": float(row["total_tokens"]),
            }

    def get_cost_breakdown(self) -> Dict[str, Dict[str, Dict[str, float]]]:
        with self._lock:
            by_provider = {
                r["provider"]: {"cost_usd": round(float(r["c"]), 6), "tokens": float(r["t"]), "calls": float(r["n"])}
                for r in self._conn.execute(
                    "SELECT provider, SUM(cost_usd) c, SUM(input_tokens+output_tokens) t, COUNT(*) n FROM usage_events GROUP BY provider"
                ).fetchall()
            }
            by_agent = {
                (r["agent"] or "sistema"): {"cost_usd": round(float(r["c"]), 6), "tokens": float(r["t"]), "calls": float(r["n"])}
                for r in self._conn.execute(
                    "SELECT agent, SUM(cost_usd) c, SUM(input_tokens+output_tokens) t, COUNT(*) n FROM usage_events GROUP BY agent"
                ).fetchall()
            }
            return {"by_provider": by_provider, "by_agent": by_agent}

    def get_alerts(self, limit: int = 50) -> List[QuotaAlert]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alerts ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                QuotaAlert(
                    timestamp=datetime.fromtimestamp(r["ts"], tz=timezone.utc),
                    provider=r["provider"],
                    window_name=r["window_name"],
                    threshold_pct=int(r["threshold_pct"]),
                    used_pct=float(r["used_pct"]),
                    message=r["message"],
                )
                for r in rows
            ]

    def _check_alerts(self, provider: str) -> List[QuotaAlert]:
        emitted: List[QuotaAlert] = []
        now = self.clock.now()
        for ws in self.get_provider_windows(provider):
            for th in self.ALERT_THRESHOLDS:
                if ws.used_pct >= th:
                    msg = (
                        f"Provedor '{provider}' atingiu {ws.used_pct:.1f}% "
                        f"da janela '{ws.window_name}' (limite de alerta {th}%)."
                    )
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO alerts
                        (ts, provider, window_name, window_start, threshold_pct, used_pct, message)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            now.timestamp(),
                            provider,
                            ws.window_name,
                            ws.window_start.isoformat(),
                            th,
                            ws.used_pct,
                            msg,
                        ),
                    )
                    if cur.rowcount > 0:
                        self._conn.commit()
                        alert = QuotaAlert(
                            timestamp=now,
                            provider=provider,
                            window_name=ws.window_name,
                            threshold_pct=th,
                            used_pct=ws.used_pct,
                            message=msg,
                        )
                        emitted.append(alert)
                        if self.on_alert:
                            self.on_alert(alert)
        return emitted
