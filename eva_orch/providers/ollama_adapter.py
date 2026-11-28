"""Adaptador para modelos locais via Ollama (HTTP local via httpx)."""
from __future__ import annotations

import time
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from ..config import ProviderConfig
from ..errors import (
    InvalidRequestError,
    OverloadedError,
    ProviderError,
    ProviderTimeoutError,
)
from ..types import (
    CompletionRequest,
    CompletionResponse,
    ConfidenceLevel,
    ContentBlock,
    HealthStatus,
    ModelCapabilities,
    QuotaInfo,
    StreamChunk,
    TextBlock,
    TokenUsage,
    ToolUseBlock,
    estimate_tokens_heuristic,
)
from .base import capabilities_from_config, register_provider
from .openai_adapter import to_openai_messages, to_openai_tools


class OllamaAdapter:
    """Adaptador local para Ollama (`http://127.0.0.1:11434` por padrão)."""

    provider_type = "ollama"

    def __init__(self, config: ProviderConfig, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.config = config
        self.name = config.name
        self.base_url = (config.base_url or "http://127.0.0.1:11434").rstrip("/")
        self._http = http_client

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_from_config(self.config, model)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        payload: Dict[str, Any] = {
            "model": request.model,
            "messages": to_openai_messages(request.messages, request.system),
            "stream": False,
            "options": {"num_predict": request.max_tokens},
        }
        if request.temperature is not None:
            payload["options"]["temperature"] = request.temperature
        if request.tools:
            payload["tools"] = to_openai_tools(request.tools)
        if request.json_schema:
            payload["format"] = request.json_schema

        t0 = time.perf_counter()
        try:
            if self._http is not None:
                resp = await self._http.post(
                    f"{self.base_url}/api/chat", json=payload, timeout=self.config.timeout_seconds
                )
            else:
                async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                    resp = await client.post(f"{self.base_url}/api/chat", json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(self.name, f"Ollama timeout: {exc}") from exc
        except httpx.HTTPError as exc:
            raise OverloadedError(self.name, f"Ollama inacessível em {self.base_url}: {exc}") from exc

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            if resp.status_code == 400:
                raise InvalidRequestError(self.name, resp.text[:400])
            raise ProviderError(self.name, resp.text[:400], retryable=resp.status_code >= 500, status_code=resp.status_code)

        data = resp.json()
        msg = data.get("message") or {}
        blocks: List[ContentBlock] = []
        if msg.get("content"):
            blocks.append(TextBlock(text=str(msg["content"])))
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            blocks.append(
                ToolUseBlock(
                    id=f"ollama-call-{idx}",
                    name=str(fn.get("name", "")),
                    input=dict(fn.get("arguments") or {}),
                )
            )
        has_usage = "prompt_eval_count" in data or "eval_count" in data
        usage = TokenUsage(
            input_tokens=int(data.get("prompt_eval_count", 0) or 0),
            output_tokens=int(data.get("eval_count", 0) or 0),
            confidence=ConfidenceLevel.EXATO if has_usage else ConfidenceLevel.ESTIMADO,
        )
        stop_reason = "tool_use" if any(isinstance(b, ToolUseBlock) for b in blocks) else "end_turn"
        return CompletionResponse(
            content=blocks,
            stop_reason=stop_reason,
            usage=usage,
            model=str(data.get("model") or request.model),
            provider=self.name,
            latency_ms=latency_ms,
        )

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
        return QuotaInfo(
            provider=self.name,
            model=model,
            confidence=ConfidenceLevel.EXATO,
            source="ollama-local",
        )

    async def health_check(self) -> HealthStatus:
        t0 = time.perf_counter()
        try:
            if self._http is not None:
                resp = await self._http.get(f"{self.base_url}/api/tags", timeout=5.0)
            else:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(f"{self.base_url}/api/tags")
            latency = (time.perf_counter() - t0) * 1000.0
            if resp.status_code == 200:
                return HealthStatus(ok=True, status="saudavel", latency_ms=latency, message="Ollama online")
            return HealthStatus(ok=False, status="indisponivel", latency_ms=latency, message=f"HTTP {resp.status_code}")
        except Exception as exc:
            return HealthStatus(ok=False, status="indisponivel", message=f"Ollama offline: {exc}")


@register_provider("ollama")
def _build_ollama(config: ProviderConfig) -> OllamaAdapter:
    return OllamaAdapter(config)
