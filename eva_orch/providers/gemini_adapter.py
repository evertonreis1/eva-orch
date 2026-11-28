"""Adaptador oficial para Google Gemini (SDK google-genai) com importação preguiçosa."""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Dict, List, Optional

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
    Message,
    ModelCapabilities,
    QuotaInfo,
    Role,
    StreamChunk,
    TextBlock,
    TokenUsage,
    ToolResultBlock,
    ToolUseBlock,
    estimate_tokens_heuristic,
)
from .base import capabilities_from_config, register_provider


def to_gemini_contents(messages: List[Message]) -> List[Dict[str, Any]]:
    """Traduz mensagens neutras para o formato contents da API Gemini."""
    contents: List[Dict[str, Any]] = []
    for msg in messages:
        if msg.role == Role.SYSTEM:
            continue
        role = "model" if msg.role == Role.ASSISTANT else "user"
        parts: List[Dict[str, Any]] = []
        for b in msg.content:
            if isinstance(b, TextBlock):
                parts.append({"text": b.text})
            elif isinstance(b, ToolUseBlock):
                parts.append({"function_call": {"name": b.name, "args": b.input}})
            elif isinstance(b, ToolResultBlock):
                parts.append(
                    {
                        "function_response": {
                            "name": b.tool_use_id,
                            "response": {"content": b.content, "is_error": b.is_error},
                        }
                    }
                )
        if parts:
            contents.append({"role": role, "parts": parts})
    return contents


def from_gemini_response(
    raw: Any,
    provider_name: str,
    model: str,
    latency_ms: float,
) -> CompletionResponse:
    blocks: List[ContentBlock] = []
    candidates = getattr(raw, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        for idx, part in enumerate(getattr(content, "parts", None) or []):
            text = getattr(part, "text", None)
            if text:
                blocks.append(TextBlock(text=str(text)))
            fc = getattr(part, "function_call", None)
            if fc is not None:
                blocks.append(
                    ToolUseBlock(
                        id=f"gemini-call-{idx}",
                        name=str(getattr(fc, "name", "")),
                        input=dict(getattr(fc, "args", {}) or {}),
                    )
                )
    elif getattr(raw, "text", None):
        blocks.append(TextBlock(text=str(raw.text)))

    usage_meta = getattr(raw, "usage_metadata", None)
    usage = TokenUsage(
        input_tokens=int(getattr(usage_meta, "prompt_token_count", 0) or 0),
        output_tokens=int(getattr(usage_meta, "candidates_token_count", 0) or 0),
        confidence=ConfidenceLevel.DA_API if usage_meta is not None else ConfidenceLevel.ESTIMADO,
    )
    stop_reason = "tool_use" if any(isinstance(b, ToolUseBlock) for b in blocks) else "end_turn"
    return CompletionResponse(
        content=blocks,
        stop_reason=stop_reason,
        usage=usage,
        model=model,
        provider=provider_name,
        latency_ms=latency_ms,
    )


class GeminiAdapter:
    """Adaptador oficial Google Gemini (requer `pip install google-genai`)."""

    provider_type = "gemini"

    def __init__(self, config: ProviderConfig, client: Any = None) -> None:
        self.config = config
        self.name = config.name
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import google.genai as genai
            except ImportError as exc:
                raise ProviderError(
                    self.name,
                    "SDK google-genai não instalado. Instale com: pip install 'eva-orch[gemini]'",
                ) from exc
            api_key = self.config.resolve_api_key()
            if not api_key:
                raise AuthError(
                    self.name,
                    f"Chave de API ausente (variável {self.config.api_key_env or 'GEMINI_API_KEY'}).",
                )
            self._client = genai.Client(api_key=api_key)
        return self._client

    def capabilities(self, model: str) -> ModelCapabilities:
        return capabilities_from_config(self.config, model)

    def _map_exception(self, exc: Exception) -> ProviderError:
        code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        msg = str(exc)
        low = msg.lower()
        if code in (401, 403) or "api key" in low:
            return AuthError(self.name, msg)
        if code == 429 or "resource_exhausted" in low:
            if "quota" in low:
                return QuotaExhaustedError(self.name, msg)
            return RateLimitedError(self.name, msg)
        if code in (500, 503):
            return OverloadedError(self.name, msg)
        if "safety" in low or "blocked" in low:
            return ContentBlockedError(self.name, msg)
        if "timeout" in low:
            return ProviderTimeoutError(self.name, msg)
        if code in (400, 422):
            return InvalidRequestError(self.name, msg)
        return ProviderError(self.name, msg, retryable=bool(code and int(code) >= 500))

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        client = self._get_client()
        contents = to_gemini_contents(request.messages)
        cfg: Dict[str, Any] = {"max_output_tokens": request.max_tokens}
        if request.system:
            cfg["system_instruction"] = request.system
        if request.temperature is not None:
            cfg["temperature"] = request.temperature
        if request.json_schema:
            cfg["response_mime_type"] = "application/json"
            cfg["response_schema"] = request.json_schema
        if request.tools:
            cfg["tools"] = [
                {
                    "function_declarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.input_schema,
                        }
                        for t in request.tools
                    ]
                }
            ]

        t0 = time.perf_counter()
        try:
            raw = await asyncio.to_thread(
                client.models.generate_content,
                model=request.model,
                contents=contents,
                config=cfg,
            )
        except ProviderError:
            raise
        except Exception as exc:
            raise self._map_exception(exc) from exc
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return from_gemini_response(raw, self.name, request.model, latency_ms)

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
            res = await asyncio.to_thread(
                client.models.count_tokens,
                model=request.model,
                contents=to_gemini_contents(request.messages),
            )
            return int(getattr(res, "total_tokens", 0)), ConfidenceLevel.DA_API
        except Exception:
            total = estimate_tokens_heuristic(request.system)
            for m in request.messages:
                total += estimate_tokens_heuristic(m.plain_text())
            return total, ConfidenceLevel.ESTIMADO

    async def get_quota_info(self, model: Optional[str] = None) -> QuotaInfo:
        # API Gemini não expõe cota mensal restante em endpoint padrão; rastreamento é local/manual.
        return QuotaInfo(
            provider=self.name,
            model=model,
            confidence=ConfidenceLevel.ESTIMADO,
            source="local",
        )

    async def health_check(self) -> HealthStatus:
        t0 = time.perf_counter()
        try:
            if not self.config.resolve_api_key():
                return HealthStatus(ok=False, status="indisponivel", message="Chave GEMINI não configurada.")
            self._get_client()
            return HealthStatus(
                ok=True,
                status="saudavel",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                message="Adaptador Gemini configurado e pronto.",
            )
        except Exception as exc:
            return HealthStatus(ok=False, status="indisponivel", message=str(exc))


@register_provider("gemini")
def _build_gemini(config: ProviderConfig) -> GeminiAdapter:
    return GeminiAdapter(config)
