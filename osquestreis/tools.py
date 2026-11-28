"""Ferramentas que os agentes podem usar (tool use), validação, sandbox e ponte MCP."""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from .config import PoliciesConfig
from .security.sandbox import run_python_sandboxed, safe_workspace_path
from .types import ToolSpec

_TIPOS: Dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


@dataclass
class Tool:
    name: str
    description: str
    func: Callable[..., Any]
    input_schema: Dict[str, Any]
    dangerous: bool = False

    def spec(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema,
        )

    def validate_args(self, kwargs: Dict[str, Any]) -> None:
        required = self.input_schema.get("required", [])
        missing = [r for r in required if r not in kwargs]
        if missing:
            raise ValueError(f"Argumentos obrigatórios ausentes em '{self.name}': {', '.join(missing)}")

    def __call__(self, **kwargs: Any) -> Any:
        self.validate_args(kwargs)
        return self.func(**kwargs)


def tool(
    description: Optional[str] = None,
    name: Optional[str] = None,
    *,
    dangerous: bool = False,
) -> Callable[[Callable[..., Any]], Tool]:
    """Decorator que transforma uma função Python em Tool, inferindo o schema pelos type hints."""

    def deco(fn: Callable[..., Any]) -> Tool:
        props: Dict[str, Any] = {}
        required: list[str] = []
        for p in inspect.signature(fn).parameters.values():
            props[p.name] = {"type": _TIPOS.get(p.annotation, "string")}
            if p.default is inspect.Parameter.empty:
                required.append(p.name)
        schema: Dict[str, Any] = {"type": "object", "properties": props, "required": required}
        return Tool(
            name=name or fn.__name__,
            description=description or (fn.__doc__ or "").strip(),
            func=fn,
            input_schema=schema,
            dangerous=dangerous,
        )

    return deco


def mcp_tool_adapter(
    name: str,
    description: str,
    input_schema: Dict[str, Any],
    invoker: Callable[[str, Dict[str, Any]], Any | Awaitable[Any]],
    *,
    dangerous: bool = False,
) -> Tool:
    """Encapsula uma ferramenta externa de um servidor MCP como Tool do osquestreis."""

    def _call(**kwargs: Any) -> Any:
        return invoker(name, kwargs)

    return Tool(
        name=name,
        description=description,
        func=_call,
        input_schema=input_schema,
        dangerous=dangerous,
    )


def builtin_tools(workspace: str | Path, policies: Optional[PoliciesConfig] = None) -> Dict[str, Tool]:
    """Ferramentas prontas, confinadas ao workspace (bloqueio de path traversal e symlinks)."""
    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    pol = policies or PoliciesConfig()

    @tool("Lista os arquivos do workspace (caminho relativo opcional).")
    def list_files(path: str = ".") -> str:
        base = safe_workspace_path(root, path)
        itens = sorted(str(p.relative_to(root)) for p in base.rglob("*") if p.is_file())
        return "\n".join(itens[:200]) or "(vazio)"

    @tool("Lê um arquivo de texto do workspace.")
    def read_file(path: str) -> str:
        return safe_workspace_path(root, path).read_text(encoding="utf-8")[:20000]

    @tool("Escreve (ou sobrescreve) um arquivo de texto no workspace.", dangerous=True)
    def write_file(path: str, content: str) -> str:
        p = safe_workspace_path(root, path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Arquivo salvo: {path} ({len(content)} caracteres)"

    @tool("Executa código Python isolado no workspace e retorna stdout/stderr.", dangerous=True)
    def run_python(code: str) -> str:
        return run_python_sandboxed(
            root,
            code,
            timeout_seconds=pol.sandbox_timeout_seconds,
            memory_mb=pol.sandbox_memory_mb,
            use_container=pol.sandbox_use_container,
            network_enabled=pol.sandbox_network_enabled,
        )

    return {t.name: t for t in (list_files, read_file, write_file, run_python)}
