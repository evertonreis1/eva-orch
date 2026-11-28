"""Adaptador oficial para Anthropic (Claude) com importação preguiçosa do SDK."""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional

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
    ContentBlock,
    HealthStatus,
    ImageBlock,
    Message,
    ModelCapabilities,
    QuotaInfo,
    RateLimitInfo,
    Role,
    StreamChunk,
    TextBlock,
    TokenUsage,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    estimate_tokens_heuristic,
)
from .base import capabilities_from_config, register_provider


def to_anthropic_messages(messages: List[Message]) -> List[Dict[str, Any]]:
    """Traduz mensagens neutras para o formato da API Anthropic Messages."""
    out: List[Dict[str, Any]] = []
    for msg in messages:
        if msg.role == Role.SYSTEM:
            continue
        role = "user" if msg.role in (Role.USER, Role.TOOL) else "assistant"
        blocks: List[Dict[str, Any]] = []
        for b in msg.content:
            if isinstance(b, TextBlock):
                blocks.append({"type": "text", "text": b.text})
            elif isinstance(b, ImageBlock):
                if b.data_base64:
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": b.media_type,
                                "data": b.data_base64,
                            },
                        }
                    )
                elif b.url:
                    blocks.append({"type": "image", "source": {"type": "url", "url": b.url}})
            elif isinstance(b, ToolUseBlock):
                blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
            elif isinstance(b, ToolResultBlock):
                blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": b.tool_use_id,
                        "content": b.content,
                        "is_error": b.is_error,
                    }
                )
        if blocks:
            out.append({"role": role, "content": blocks})
    return out


def to_anthropic_tools(tools: List[ToolSpec]) -> List[Dict[str, Any]]:
    return [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        for t in tools
    ]


def parse_anthropic_rate_headers(headers: Mapping[str, str]) -> Optional[RateLimitInfo]:
    """Extrai limites de taxa dos headers oficiais anthropic-ratelimit-*."""
    low = {k.lower(): v for k, v in headers.items()}

    def _int(key: str) -> Optional[int]:
        v = low.get(key)
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None

    def _dt(key: str) -> Optional[datetime]:
        v = low.get(key)
        if not v:
            return None
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None

    rem_req = _int("anthropic-ratelimit-requests-remaining")
    lim_req = _int("anthropic-ratelimit-requests-limit")
    rem_tok = _int("anthropic-ratelimit-tokens-remaining")
    lim_tok = _int("anthropic-ratelimit-tokens-limit")
    if rem_req is None and rem_tok is None:
        return None
    return RateLimitInfo(
        remaining_requests=rem_req,
        limit_requests=lim_req,
        remaining_tokens=rem_tok,
        limit_tokens=lim_tok,
        reset_requests_at=_dt("anthropic-ratelimit-requests-reset"),
        reset_tokens_at=_dt("anthropic-ratelimit-tokens-reset"),
        confidence=ConfidenceLevel.DA_API,
    )


def from_anthropic_response(
    raw: Any,
    provider_name: str,
    model: str,
    latency_ms: float,
    rate_limit: Optional[RateLimitInfo] = None,
) -> CompletionResponse:
    blocks: List[ContentBlock] = []
    for b in getattr(raw, "content", []):
        btype = getattr(b, "type", "")
        if btype == "text":
            blocks.append(TextBlock(text=getattr(b, "text", "")))
        elif btype == "tool_use":
            blocks.append(
                ToolUseBlock(
                    id=str(getattr(b, "id", "")),
                    name=str(getattr(b, "name", "")),
                    input=dict(getattr(b, "input", {}) or {}),
                )
            )
    usage_raw = getattr(raw, "usage", None)
    usage = TokenUsage(
        input_tokens=int(getattr(usage_raw, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage_raw, "output_tokens", 0) or 0),
        confidence=ConfidenceLevel.DA_API if usage_raw is not None else ConfidenceLevel.ESTIMADO,
    )
    return CompletionResponse(
        content=blocks,
        stop_reason=str(getattr(raw, "stop_reason", "end_turn") or "end_turn"),
        usage=usage,
        model=str(getattr(raw, "model", model) or model),
        provider=provider_name,
        rate_limit=rate_limit,
        latency_ms=latency_ms,
        raw_id=getattr(raw, "id", None),
    )


class AnthropicAdapter:
    """Adaptador oficial Anthropic (requer `pip install anthropic`)."""

    provider_type = "anthropic"

    def __init__(self, config: ProviderConfig, client: Any = None) -> None:
        self.config = config
        self.name = config.name
        self._client = client
        self._last_rate_limit: Optional[RateLimitInfo] = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise ProviderError(
                    self.name,
                    "SDK da Anthropic não instalado. Instale com: pip install 'osquestreis[anthropic]'",
                ) from exc
            api_key = self.config.resolve_api_key()
            if not api_key:
                raise AuthError(
                    self.name,
                    f"Chave de API ausente (variável {self.config.api_key_env or 'ANTHROPIC_API_KEY'}).",
                )
            kwargs: Dict[str, Any] = {"api_key": api_key, "timeout": self.config.timeout_seconds}
            if self.config.base_url:
                kwargs["base_url"] = self.config.base_url
            self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_from_config(self.config, model)

    def _map_exception(self, exc: Exception) -> ProviderError:
        status = getattr(exc, "status_code", None)
        msg = str(exc)
        headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
        retry_after_raw = headers.get("retry-after") if hasattr(headers, "get") else None
        retry_after = float(retry_after_raw) if retry_after_raw and str(retry_after_raw).isdigit() else None
        low_msg = msg.lower()
        if status in (401, 403):
            return AuthError(self.name, msg)
        if status == 429:
            if "credit" in low_msg or "quota" in low_msg or "balance" in low_msg:
                return QuotaExhaustedError(self.name, msg)
            return RateLimitedError(self.name, msg, retry_after=retry_after)
        if status in (503, 529):
            return OverloadedError(self.name, msg, retry_after=retry_after)
        if status in (400, 422):
            if "safety" in low_msg or "content" in low_msg and "blocked" in low_msg:
                return ContentBlockedError(self.name, msg)
            return InvalidRequestError(self.name, msg)
        if "timeout" in type(exc).__name__.lower() or "timed out" in low_msg:
            return ProviderTimeoutError(self.name, msg)
        return ProviderError(self.name, msg, retryable=status is not None and status >= 500, status_code=status)

    def _build_kwargs(self, request: CompletionRequest) -> Dict[str, Any]:
        system = request.system
        if request.json_schema:
            system = (
                f"{system}\n\nResponda exclusivamente com JSON válido seguindo o schema:\n"
                f"{json.dumps(request.json_schema, ensure_ascii=False)}"
            ).strip()
        kwargs: Dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": to_anthropic_messages(request.messages),
        }
        if system:
            kwargs["system"] = system
        if request.tools:
            kwargs["tools"] = to_anthropic_tools(request.tools)
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        return kwargs

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        client = self._get_client()
        kwargs = self._build_kwargs(request)
        t0 = time.perf_counter()
        try:
            if hasattr(client.messages, "with_raw_response"):
                raw_resp = await client.messages.with_raw_response.create(**kwargs)
                rate_limit = parse_anthropic_rate_headers(getattr(raw_resp, "headers", {}))
                parsed = raw_resp.parse()
            else:
                parsed = await client.messages.create(**kwargs)
                rate_limit = None
        except ProviderError:
            raise
        except Exception as exc:
            raise self._map_exception(exc) from exc
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if rate_limit is not None:
            self._last_rate_limit = rate_limit
        return from_anthropic_response(parsed, self.name, request.model, latency_ms, rate_limit)

    async def stream(self, request: CompletionRequest) -> AsyncIterator[StreamChunk]:
        resp = await self.complete(request)
        txt = resp.text()
        if txt:
            yield StreamChunk(text_delta=txt)
        for tc in resp.tool_uses():
            yield StreamChunk(tool_use=tc)
        yield StreamChunk(finish_reason=resp.stop_reason, usage=resp.usage)

    async def count_tokens(self, request: CompletionRequest) -> tuple[int, ConfidenceLevel]:
        try:
            client = self._get_client()
            if hasattr(client.messages, "count_tokens"):
                kwargs = self._build_kwargs(request)
                kwargs.pop("max_tokens", None)
                kwargs.pop("temperature", None)
                res = await client.messages.count_tokens(**kwargs)
                return int(getattr(res, "input_tokens", 0)), ConfidenceLevel.DA_API
        except Exception:
            pass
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
                reset_at=rl.reset_tokens_at or rl.reset_requests_at,
                confidence=ConfidenceLevel.DA_API,
                source="anthropic-ratelimit-headers",
            )
        return QuotaInfo(
            provider=self.name,
            model=model,
            confidence=ConfidenceLevel.ESTIMADO,
            source="local",
        )

    async def health_check(self) -> HealthStatus:
        t0 = time.perf_counter()
        try:
            api_key = self.config.resolve_api_key()
            if not api_key:
                return HealthStatus(
                    ok=False,
                    status="indisponivel",
                    message="Chave ANTHROPIC não configurada.",
                )
            self._get_client()
            return HealthStatus(
                ok=True,
                status="saudavel",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                message="Adaptador Anthropic configurado e pronto.",
            )
        except Exception as exc:
            return HealthStatus(ok=False, status="indisponivel", message=str(exc))


@register_provider("anthropic")
def _build_anthropic(config: ProviderConfig) -> AnthropicAdapter:
    return AnthropicAdapter(config)
