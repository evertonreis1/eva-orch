"""Adaptador genérico para qualquer endpoint compatível com OpenAI Chat Completions."""
from __future__ import annotations

import time
from typing import Any, AsyncIterator, Dict, Optional

import httpx

from ..config import ProviderConfig
from ..errors import (
    AuthError,
    ContentBlockedError,
    InvalidRequestError,
    OverloadedError,
    ProviderError,
    ProviderTimeoutError,
    QuotaExhaustedError,
    RateLimitedError,
)
from ..types import (
    CompletionRequest,
    CompletionResponse,
    ConfidenceLevel,
    HealthStatus,
    ModelCapabilities,
    QuotaInfo,
    RateLimitInfo,
    StreamChunk,
    estimate_tokens_heuristic,
)
from .base import capabilities_from_config, register_provider
from .openai_adapter import (
    from_openai_dict,
    parse_openai_rate_headers,
    to_openai_messages,
    to_openai_tools,
)


class OpenAICompatAdapter:
    """Adaptador HTTP genérico para servidores OpenAI-compatíveis (vLLM, LM Studio, OpenRouter etc.)."""

    provider_type = "openai_compat"

    def __init__(self, config: ProviderConfig, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.config = config
        self.name = config.name
        self.base_url = (config.base_url or "http://127.0.0.1:8000/v1").rstrip("/")
        self._http = http_client
        self._last_rate_limit: Optional[RateLimitInfo] = None

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_from_config(self.config, model)

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        api_key = self.config.resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        payload: Dict[str, Any] = {
            "model": request.model,
            "messages": to_openai_messages(request.messages, request.system),
            "max_tokens": request.max_tokens,
        }
        if request.tools:
            payload["tools"] = to_openai_tools(request.tools)
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.json_schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "structured_output", "schema": request.json_schema},
            }

        t0 = time.perf_counter()
        try:
            if self._http is not None:
                resp = await self._http.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=self.config.timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                    resp = await client.post(
                        f"{self.base_url}/chat/completions",
                        json=payload,
                        headers=self._headers(),
                    )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise OverloadedError(self.name, str(exc)) from exc

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code in (401, 403):
            raise AuthError(self.name, resp.text[:400])
        if resp.status_code == 429:
            body_low = resp.text.lower()
            retry_after_hdr = resp.headers.get("retry-after")
            retry_after = float(retry_after_hdr) if retry_after_hdr and retry_after_hdr.isdigit() else None
            if "quota" in body_low:
                raise QuotaExhaustedError(self.name, resp.text[:400])
            raise RateLimitedError(self.name, resp.text[:400], retry_after=retry_after)
        if resp.status_code in (500, 502, 503):
            raise OverloadedError(self.name, resp.text[:400])
        if resp.status_code in (400, 422):
            if "safety" in resp.text.lower() or "content_filter" in resp.text.lower():
                raise ContentBlockedError(self.name, resp.text[:400])
            raise InvalidRequestError(self.name, resp.text[:400])
        if resp.status_code >= 400:
            raise ProviderError(self.name, resp.text[:400], status_code=resp.status_code)

        rate_limit = parse_openai_rate_headers(resp.headers)
        if rate_limit is not None:
            self._last_rate_limit = rate_limit
        return from_openai_dict(resp.json(), self.name, request.model, latency_ms, rate_limit)

    async def stream(self, request: CompletionRequest) -> AsyncIterator[StreamChunk]:
        resp = await self.complete(request)
        txt = resp.text()
        if txt:
            yield StreamChunk(text_delta=txt)
        for tc in resp.tool_uses():
            yield StreamChunk(tool_use=tc)
        yield StreamChunk(finish_reason=resp.stop_reason, usage=resp.usage)

    async def count_tokens(self, request: CompletionRequest) -> tuple[int, ConfidenceLevel]:
        total = estimate_tokens_heuristic(request.system)
        for m in request.messages:
            total += estimate_tokens_heuristic(m.plain_text())
        return total, ConfidenceLevel.ESTIMADO

    async def get_quota_info(self, model: Optional[str] = None) -> QuotaInfo:
        if self._last_rate_limit is not None:
            rl = self._last_rate_limit
            return QuotaInfo(
                provider=self.name,
                model=model,
                remaining_tokens=rl.remaining_tokens,
                limit_tokens=rl.limit_tokens,
                remaining_requests=rl.remaining_requests,
                limit_requests=rl.limit_requests,
                confidence=ConfidenceLevel.DA_API,
                source="openai-compat-headers",
            )
        return QuotaInfo(provider=self.name, model=model, confidence=ConfidenceLevel.ESTIMADO, source="local")

    async def health_check(self) -> HealthStatus:
        t0 = time.perf_counter()
        try:
            if self._http is not None:
                resp = await self._http.get(
                    f"{self.base_url}/models", headers=self._headers(), timeout=5.0
                )
            else:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(f"{self.base_url}/models", headers=self._headers())
            latency = (time.perf_counter() - t0) * 1000.0
            if resp.status_code < 400:
                return HealthStatus(ok=True, status="saudavel", latency_ms=latency, message="Endpoint online")
            return HealthStatus(ok=False, status="indisponivel", latency_ms=latency, message=f"HTTP {resp.status_code}")
        except Exception as exc:
            return HealthStatus(ok=False, status="indisponivel", message=str(exc))


@register_provider("openai_compat")
def _build_openai_compat(config: ProviderConfig) -> OpenAICompatAdapter:
    return OpenAICompatAdapter(config)
