"""Adaptador oficial para OpenAI (GPT) com importação preguiçosa do SDK."""
from __future__ import annotations

import json
import time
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


def to_openai_messages(messages: List[Message], system: str = "") -> List[Dict[str, Any]]:
    """Traduz mensagens neutras para o formato OpenAI Chat Completions."""
    out: List[Dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for msg in messages:
        if msg.role == Role.SYSTEM:
            out.append({"role": "system", "content": msg.plain_text()})
            continue

        tool_results = [b for b in msg.content if isinstance(b, ToolResultBlock)]
        if tool_results:
            for tr in tool_results:
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": tr.tool_use_id,
                        "content": tr.content,
                    }
                )
            continue

        tool_uses = [b for b in msg.content if isinstance(b, ToolUseBlock)]
        if msg.role == Role.ASSISTANT and tool_uses:
            out.append(
                {
                    "role": "assistant",
                    "content": msg.plain_text() or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.input, ensure_ascii=False),
                            },
                        }
                        for tc in tool_uses
                    ],
                }
            )
            continue

        has_image = any(isinstance(b, ImageBlock) for b in msg.content)
        if has_image:
            parts: List[Dict[str, Any]] = []
            for b in msg.content:
                if isinstance(b, TextBlock):
                    parts.append({"type": "text", "text": b.text})
                elif isinstance(b, ImageBlock):
                    url = b.url or (
                        f"data:{b.media_type};base64,{b.data_base64}" if b.data_base64 else ""
                    )
                    if url:
                        parts.append({"type": "image_url", "image_url": {"url": url}})
            out.append({"role": msg.role.value, "content": parts})
        else:
            out.append({"role": msg.role.value, "content": msg.plain_text()})
    return out


def to_openai_tools(tools: List[ToolSpec]) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


def parse_openai_rate_headers(headers: Mapping[str, str]) -> Optional[RateLimitInfo]:
    low = {k.lower(): v for k, v in headers.items()}

    def _int(key: str) -> Optional[int]:
        v = low.get(key)
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None

    rem_req = _int("x-ratelimit-remaining-requests")
    lim_req = _int("x-ratelimit-limit-requests")
    rem_tok = _int("x-ratelimit-remaining-tokens")
    lim_tok = _int("x-ratelimit-limit-tokens")
    if rem_req is None and rem_tok is None:
        return None
    return RateLimitInfo(
        remaining_requests=rem_req,
        limit_requests=lim_req,
        remaining_tokens=rem_tok,
        limit_tokens=lim_tok,
        confidence=ConfidenceLevel.DA_API,
    )


def from_openai_dict(
    data: Dict[str, Any],
    provider_name: str,
    model: str,
    latency_ms: float,
    rate_limit: Optional[RateLimitInfo] = None,
) -> CompletionResponse:
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    blocks: List[ContentBlock] = []
    content_text = message.get("content")
    if content_text:
        blocks.append(TextBlock(text=str(content_text)))
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        try:
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except json.JSONDecodeError:
            parsed_args = {"raw": raw_args}
        blocks.append(
            ToolUseBlock(
                id=str(tc.get("id", "")),
                name=str(fn.get("name", "")),
                input=parsed_args,
            )
        )
    finish = str(choice.get("finish_reason") or "stop")
    stop_reason = "tool_use" if (finish == "tool_calls" or any(isinstance(b, ToolUseBlock) for b in blocks)) else "end_turn"
    usage_raw = data.get("usage")
    usage = TokenUsage(
        input_tokens=int((usage_raw or {}).get("prompt_tokens", 0) or 0),
        output_tokens=int((usage_raw or {}).get("completion_tokens", 0) or 0),
        confidence=ConfidenceLevel.DA_API if usage_raw else ConfidenceLevel.ESTIMADO,
    )
    return CompletionResponse(
        content=blocks,
        stop_reason=stop_reason,
        usage=usage,
        model=str(data.get("model") or model),
        provider=provider_name,
        rate_limit=rate_limit,
        latency_ms=latency_ms,
        raw_id=data.get("id"),
    )


class OpenAIAdapter:
    """Adaptador oficial OpenAI (requer `pip install openai`)."""

    provider_type = "openai"

    def __init__(self, config: ProviderConfig, client: Any = None) -> None:
        self.config = config
        self.name = config.name
        self._client = client
        self._last_rate_limit: Optional[RateLimitInfo] = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import openai
            except ImportError as exc:
                raise ProviderError(
                    self.name,
                    "SDK da OpenAI não instalado. Instale com: pip install 'osquestreis[openai]'",
                ) from exc
            api_key = self.config.resolve_api_key()
            if not api_key:
                raise AuthError(
                    self.name,
                    f"Chave de API ausente (variável {self.config.api_key_env or 'OPENAI_API_KEY'}).",
                )
            kwargs: Dict[str, Any] = {"api_key": api_key, "timeout": self.config.timeout_seconds}
            if self.config.base_url:
                kwargs["base_url"] = self.config.base_url
            self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_from_config(self.config, model)

    def _map_exception(self, exc: Exception) -> ProviderError:
        status = getattr(exc, "status_code", None)
        msg = str(exc)
        low_msg = msg.lower()
        if status in (401, 403):
            return AuthError(self.name, msg)
        if status == 429:
            if "insufficient_quota" in low_msg or "exceeded your current quota" in low_msg:
                return QuotaExhaustedError(self.name, msg)
            return RateLimitedError(self.name, msg)
        if status in (500, 502, 503):
            return OverloadedError(self.name, msg)
        if status in (400, 422):
            if "content_filter" in low_msg or "policy" in low_msg:
                return ContentBlockedError(self.name, msg)
            return InvalidRequestError(self.name, msg)
        if "timeout" in type(exc).__name__.lower() or "timed out" in low_msg:
            return ProviderTimeoutError(self.name, msg)
        return ProviderError(self.name, msg, retryable=status is not None and status >= 500, status_code=status)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        client = self._get_client()
        kwargs: Dict[str, Any] = {
            "model": request.model,
            "messages": to_openai_messages(request.messages, request.system),
            "max_tokens": request.max_tokens,
        }
        if request.tools:
            kwargs["tools"] = to_openai_tools(request.tools)
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if request.json_schema:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "structured_output", "schema": request.json_schema},
            }

        t0 = time.perf_counter()
        try:
            if hasattr(client.chat.completions, "with_raw_response"):
                raw_resp = await client.chat.completions.with_raw_response.create(**kwargs)
                rate_limit = parse_openai_rate_headers(getattr(raw_resp, "headers", {}))
                parsed = raw_resp.parse()
                data = parsed.model_dump() if hasattr(parsed, "model_dump") else dict(parsed)
            else:
                parsed = await client.chat.completions.create(**kwargs)
                rate_limit = None
                data = parsed.model_dump() if hasattr(parsed, "model_dump") else dict(parsed)
        except ProviderError:
            raise
        except Exception as exc:
            raise self._map_exception(exc) from exc
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if rate_limit is not None:
            self._last_rate_limit = rate_limit
        return from_openai_dict(data, self.name, request.model, latency_ms, rate_limit)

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
                source="openai-ratelimit-headers",
            )
        return QuotaInfo(provider=self.name, model=model, confidence=ConfidenceLevel.ESTIMADO, source="local")

    async def health_check(self) -> HealthStatus:
        t0 = time.perf_counter()
        try:
            if not self.config.resolve_api_key():
                return HealthStatus(ok=False, status="indisponivel", message="Chave OPENAI não configurada.")
            self._get_client()
            return HealthStatus(
                ok=True,
                status="saudavel",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                message="Adaptador OpenAI configurado e pronto.",
            )
        except Exception as exc:
            return HealthStatus(ok=False, status="indisponivel", message=str(exc))


@register_provider("openai")
def _build_openai(config: ProviderConfig) -> OpenAIAdapter:
    return OpenAIAdapter(config)
