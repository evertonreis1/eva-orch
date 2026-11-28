"""Cliente MCP leve (JSON-RPC 2.0 via HTTP ou stdio) para expor ferramentas MCP aos agentes."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Dict, List, Optional

import httpx

from .config import MCPServerConfig
from .tools import Tool, mcp_tool_adapter


class MCPClient:
    """Conecta a um servidor MCP configurado em `eva-orch.json` e descobre/executa ferramentas."""

    def __init__(
        self,
        config: MCPServerConfig,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config
        self._http = http_client
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        for hdr_name, env_var in self.config.headers_env.items():
            val = os.environ.get(env_var)
            if val:
                headers[hdr_name] = val
        return headers

    async def _rpc_http(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.config.url:
            raise ValueError(f"Servidor MCP HTTP '{self.config.name}' sem 'url' configurada.")
        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        if self._http is not None:
            resp = await self._http.post(
                self.config.url, json=payload, headers=self._headers(), timeout=self.config.timeout_seconds
            )
        else:
            async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
                resp = await client.post(self.config.url, json=payload, headers=self._headers())
        resp.raise_for_status()
        body = resp.json()
        if "error" in body and body["error"]:
            raise RuntimeError(f"MCP error ({self.config.name}): {body['error']}")
        return dict(body.get("result") or {})

    async def _rpc_stdio(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self.config.command:
            raise ValueError(f"Servidor MCP stdio '{self.config.name}' sem 'command' configurado.")
        proc = await asyncio.create_subprocess_exec(
            *self.config.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params or {}}
        ) + "\n"
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(payload.encode("utf-8")),
                timeout=self.config.timeout_seconds,
            )
        finally:
            if proc.returncode is None:
                proc.kill()
        line = stdout.decode("utf-8", errors="replace").strip().splitlines()[-1]
        body = json.loads(line)
        if "error" in body and body["error"]:
            raise RuntimeError(f"MCP stdio error ({self.config.name}): {body['error']}")
        return dict(body.get("result") or {})

    async def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.config.transport == "stdio":
            return await self._rpc_stdio(method, params)
        return await self._rpc_http(method, params)

    async def list_tools(self) -> List[Dict[str, Any]]:
        result = await self._rpc("tools/list")
        tools = result.get("tools")
        return list(tools) if isinstance(tools, list) else []

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        result = await self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        content = result.get("content")
        if isinstance(content, list):
            parts = [str(item.get("text", item)) if isinstance(item, dict) else str(item) for item in content]
            return "\n".join(parts)
        return json.dumps(result, ensure_ascii=False)

    async def discover_tools(self) -> Dict[str, Tool]:
        """Retorna mapa de ferramentas MCP prontas para uso nos agentes (`mcp:<server>:<tool>`)."""
        raw_tools = await self.list_tools()
        out: Dict[str, Tool] = {}
        for spec in raw_tools:
            raw_name = str(spec.get("name", ""))
            if not raw_name:
                continue
            full_name = f"mcp:{self.config.name}:{raw_name}"
            desc = str(spec.get("description", f"Ferramenta MCP {full_name}"))
            schema = dict(spec.get("inputSchema") or spec.get("input_schema") or {"type": "object", "properties": {}})

            async def _invoke(_name: str, args: Dict[str, Any], _raw: str = raw_name) -> str:
                return await self.call_tool(_raw, args)

            t = mcp_tool_adapter(
                name=full_name,
                description=desc,
                input_schema=schema,
                invoker=_invoke,
                dangerous=self.config.dangerous,
            )
            out[full_name] = t
        return out
