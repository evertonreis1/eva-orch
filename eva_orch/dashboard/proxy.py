"""Proxy local 100% compatível com a API da OpenAI (/v1/models e /v1/chat/completions)."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..errors import NoAvailableProviderError, ProviderError, QualityDegradationError
from ..orchestrator import Orchestrator
from ..types import (
    CompletionRequest,
    ContentBlock,
    DataSensitivity,
    Message,
    Role,
    TaskRequirements,
    TextBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    estimate_tokens_heuristic,
)

VIRTUAL_MODELS = {
    "eva-auto": "Roteamento automatico (estrategia configurada)",
    "eva-free": "Somente camadas gratuitas e modelos locais (custo zero)",
    "eva-private": "Somente modelos locais (dados confidenciais)",
    "eva-best": "Melhor qualidade disponivel",
    "eva-cheap": "Menor custo disponivel",
}


class ChatCompletionPayload(BaseModel):
    model: str = "eva-auto"
    messages: List[Dict[str, Any]]
    max_tokens: Optional[int] = 2000
    temperature: Optional[float] = None
    stream: bool = False
    tools: Optional[List[Dict[str, Any]]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


def _parse_openai_input(payload: ChatCompletionPayload) -> tuple[str, List[Message], List[ToolSpec]]:
    system_parts: List[str] = []
    messages: List[Message] = []
    for m in payload.messages:
        role_raw = str(m.get("role", "user")).lower()
        content = m.get("content")
        if role_raw == "system":
            if isinstance(content, str):
                system_parts.append(content)
            continue
        if role_raw == "tool":
            messages.append(
                Message(
                    role=Role.TOOL,
                    content=[
                        ToolResultBlock(
                            tool_use_id=str(m.get("tool_call_id", "tc")),
                            content=str(content or ""),
                        )
                    ],
                )
            )
            continue
        blocks: List[ContentBlock] = []
        if isinstance(content, str) and content:
            blocks.append(TextBlock(text=content))
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    blocks.append(TextBlock(text=str(part.get("text", ""))))
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments", "{}")
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else dict(args_raw)
            except json.JSONDecodeError:
                args = {"raw": args_raw}
            blocks.append(ToolUseBlock(id=str(tc.get("id", "tc")), name=str(fn.get("name", "")), input=args))
        role = Role.ASSISTANT if role_raw == "assistant" else Role.USER
        messages.append(Message(role=role, content=blocks or [TextBlock(text="")]))

    tool_specs: List[ToolSpec] = []
    for t in payload.tools or []:
        fn = t.get("function") or t
        if fn.get("name"):
            tool_specs.append(
                ToolSpec(
                    name=str(fn["name"]),
                    description=str(fn.get("description", "")),
                    input_schema=dict(fn.get("parameters") or fn.get("input_schema") or {"type": "object", "properties": {}}),
                )
            )
    return "\n\n".join(system_parts), messages, tool_specs


def _requirements_for_virtual_model(model: str, messages: List[Message], system: str, has_tools: bool) -> TaskRequirements:
    est = estimate_tokens_heuristic(system) + sum(estimate_tokens_heuristic(m.plain_text()) for m in messages) + 300
    strategy_override: Optional[str] = None
    sensitivity = DataSensitivity.PUBLICO
    preferred: List[str] = []

    if model == "eva-free":
        strategy_override = "somente-gratuito"
    elif model == "eva-private":
        sensitivity = DataSensitivity.CONFIDENCIAL
    elif model == "eva-best":
        strategy_override = "melhor-qualidade"
    elif model == "eva-cheap":
        strategy_override = "menor-custo"
    elif "/" in model:
        preferred = [model.split("/", 1)[0]]

    return TaskRequirements(
        min_context_tokens=est,
        needs_tools=has_tools,
        data_sensitivity=sensitivity,
        estimated_tokens=est,
        agent_name="proxy",
        preferred_providers=preferred,
        strategy_override=strategy_override,
    )


def create_proxy_router(orchestrator: Orchestrator, verify_auth: Callable[..., Any]) -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["openai-proxy"])

    @router.get("/models", dependencies=[Depends(verify_auth)])
    async def list_models() -> Dict[str, Any]:
        now = int(time.time())
        data: List[Dict[str, Any]] = [
            {"id": mid, "object": "model", "created": now, "owned_by": "eva-orch", "description": desc}
            for mid, desc in VIRTUAL_MODELS.items()
        ]
        if orchestrator.scheduler:
            for pname, prov in orchestrator.scheduler.providers.items():
                for m in prov.config.models:
                    data.append(
                        {"id": f"{pname}/{m.id}", "object": "model", "created": now, "owned_by": pname}
                    )
        return {"object": "list", "data": data}

    @router.post("/chat/completions", dependencies=[Depends(verify_auth)])
    async def chat_completions(payload: ChatCompletionPayload):
        sched = orchestrator.scheduler
        if sched is None:
            raise HTTPException(status_code=503, detail="Orquestrador sem scheduler multi-provedor.")

        system, messages, tool_specs = _parse_openai_input(payload)
        reqs = _requirements_for_virtual_model(payload.model, messages, system, bool(tool_specs))
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created = int(time.time())

        def _build_req(model_id: str) -> CompletionRequest:
            return CompletionRequest(
                model=model_id,
                messages=messages,
                system=system,
                tools=tool_specs,
                max_tokens=payload.max_tokens or 2000,
                temperature=payload.temperature,
                metadata={"source": "openai-proxy", "requested_model": payload.model},
            )

        if payload.stream:
            async def _sse_stream() -> AsyncIterator[str]:
                chunks_out: List[str] = []

                def _on_chunk(chunk: Any, prov_name: str, model_id: str) -> None:
                    if chunk.text_delta:
                        orchestrator.event_bus.emit(
                            "token_delta",
                            agent="proxy",
                            task_id=completion_id,
                            provider=prov_name,
                            model=model_id,
                            delta=chunk.text_delta,
                        )
                        evt = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": f"{prov_name}/{model_id}",
                            "choices": [{"index": 0, "delta": {"content": chunk.text_delta}, "finish_reason": None}],
                        }
                        chunks_out.append(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n")

                try:
                    resp, dec = await sched.stream_with_failover(
                        _build_req, reqs, task_id=completion_id, on_chunk=_on_chunk
                    )
                except (NoAvailableProviderError, QualityDegradationError, ProviderError) as exc:
                    err = {"error": {"message": str(exc), "type": type(exc).__name__}}
                    yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    return

                for line in chunks_out:
                    yield line
                done_evt = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": f"{dec.chosen_provider}/{dec.chosen_model}",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(done_evt, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_sse_stream(), media_type="text/event-stream")

        try:
            resp, dec = await sched.execute_with_failover(
                _build_req, reqs, task_id=completion_id
            )
        except (NoAvailableProviderError, QualityDegradationError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        msg_out: Dict[str, Any] = {"role": "assistant", "content": resp.text() or None}
        tool_uses = resp.tool_uses()
        if tool_uses:
            msg_out["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.input, ensure_ascii=False)},
                }
                for tc in tool_uses
            ]
        finish_reason = "tool_calls" if tool_uses else "stop"
        body = {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": f"{dec.chosen_provider}/{dec.chosen_model}",
            "choices": [{"index": 0, "message": msg_out, "finish_reason": finish_reason}],
            "usage": {
                "prompt_tokens": resp.usage.input_tokens,
                "completion_tokens": resp.usage.output_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
        }
        headers = {
            "X-Eva-Provider": str(dec.chosen_provider or ""),
            "X-Eva-Model": str(dec.chosen_model or ""),
            "X-Eva-Strategy": dec.strategy,
            "X-Eva-Confidence": resp.usage.confidence.value,
        }
        return JSONResponse(content=body, headers=headers)

    return router
