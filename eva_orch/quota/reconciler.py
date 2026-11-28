"""Reconciliador periódico via APIs oficiais de uso/cobrança (quando permitidas pela chave)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

import httpx

from ..config import ProviderConfig
from ..types import ConfidenceLevel
from .tracker import QuotaTracker, ReconciliationRecord

if TYPE_CHECKING:
    from ..events import EventBus

UsageFetcher = Callable[[ProviderConfig], Awaitable[Optional[int]]]


async def default_http_usage_fetcher(
    config: ProviderConfig,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Optional[int]:
    """Consulta endpoint oficial de uso configurado em `config.usage_endpoint`.

    Retorna o total de tokens reportado pela API, ou None se a chave não tiver permissão
    (401/403) ou se o endpoint não estiver configurado.
    """
    if not config.usage_endpoint:
        return None
    api_key = config.resolve_api_key()
    if not api_key:
        return None

    headers: Dict[str, str] = {"Accept": "application/json"}
    if config.type == "anthropic":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        if http_client is not None:
            resp = await http_client.get(config.usage_endpoint, headers=headers, timeout=10.0)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(config.usage_endpoint, headers=headers)
    except httpx.HTTPError:
        return None

    if resp.status_code in (401, 403, 404):
        return None
    if resp.status_code >= 400:
        return None

    data = resp.json()
    return _extract_tokens_from_usage_payload(data)


def _extract_tokens_from_usage_payload(data: Any) -> Optional[int]:
    """Extrai total de tokens de formatos comuns de APIs de usage (OpenAI/Anthropic/genérico)."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("total_tokens"), int):
        return int(data["total_tokens"])
    if isinstance(data.get("input_tokens"), int) or isinstance(data.get("output_tokens"), int):
        return int(data.get("input_tokens", 0)) + int(data.get("output_tokens", 0))
    buckets = data.get("data")
    if isinstance(buckets, list):
        total = 0
        found = False
        for item in buckets:
            if not isinstance(item, dict):
                continue
            for res in item.get("results", [item]):
                if not isinstance(res, dict):
                    continue
                if "input_tokens" in res or "output_tokens" in res:
                    total += int(res.get("input_tokens", 0)) + int(res.get("output_tokens", 0))
                    found = True
                elif "total_tokens" in res:
                    total += int(res["total_tokens"])
                    found = True
        if found:
            return total
    return None


class UsageReconciler:
    """Consulta periodicamente APIs oficiais de uso e reconcilia desvios no QuotaTracker."""

    def __init__(
        self,
        quota_tracker: QuotaTracker,
        providers: List[ProviderConfig],
        *,
        event_bus: Optional[EventBus] = None,
        fetcher: Optional[UsageFetcher] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.quota_tracker = quota_tracker
        self.providers = providers
        self.event_bus = event_bus
        self._http = http_client
        self._fetcher = fetcher
        self._task: Optional[asyncio.Task[None]] = None
        self.last_run_at: Optional[datetime] = None

    async def reconcile_once(self) -> List[ReconciliationRecord]:
        records: List[ReconciliationRecord] = []
        for cfg in self.providers:
            if not cfg.enabled:
                continue
            if self._fetcher is not None:
                tokens = await self._fetcher(cfg)
            else:
                tokens = await default_http_usage_fetcher(cfg, http_client=self._http)

            if tokens is None:
                continue

            win_name = cfg.quota_windows[0].name if cfg.quota_windows else "diaria"
            rec = self.quota_tracker.reconcile(
                cfg.name,
                win_name,
                authoritative_used_tokens=tokens,
                source=cfg.usage_endpoint or "official-usage-api",
                confidence=ConfidenceLevel.DA_API,
            )
            if rec is not None:
                records.append(rec)
                if self.event_bus:
                    self.event_bus.emit(
                        "quota_reconciled",
                        provider=cfg.name,
                        window=win_name,
                        local_tokens=rec.local_tokens,
                        authoritative_tokens=rec.authoritative_tokens,
                        deviation_tokens=rec.deviation_tokens,
                        confidence=rec.confidence.value,
                    )
        self.last_run_at = datetime.now(timezone.utc)
        return records

    def start_background(self, interval_seconds: float = 300.0) -> None:
        if self._task is not None and not self._task.done():
            return

        async def _loop() -> None:
            while True:
                try:
                    await self.reconcile_once()
                except Exception:
                    pass
                await asyncio.sleep(max(5.0, interval_seconds))

        self._task = asyncio.create_task(_loop())

    def stop_background(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None
