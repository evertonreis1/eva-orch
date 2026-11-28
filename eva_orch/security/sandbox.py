"""Sandbox de workspace (bloqueio de path traversal e symlinks) e execução isolada de Python."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict

_SENSITIVE_ENV_FRAGMENTS = ("KEY", "TOKEN", "SECRET", "PASS", "AUTH", "CREDENTIAL")


def safe_workspace_path(root: Path, rel: str) -> Path:
    """Resolve um caminho relativo garantindo confinamento estrito ao workspace (inclusive symlinks)."""
    root_resolved = root.resolve()
    raw_target = root_resolved / rel

    # Verifica componentes intermediários para bloquear symlinks que escapem do workspace
    cur = root_resolved
    for part in Path(rel).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            target = cur.resolve()
            if root_resolved != target and root_resolved not in target.parents:
                raise PermissionError(f"Symlink fora do workspace bloqueado: {rel}")

    resolved = raw_target.resolve()
    if root_resolved != resolved and root_resolved not in resolved.parents:
        raise PermissionError(f"Caminho fora do workspace: {rel}")
    return resolved


def _sanitized_env() -> Dict[str, str]:
    env: Dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(frag in ku for frag in _SENSITIVE_ENV_FRAGMENTS):
            continue
        env[k] = v
    env["PYTHONNOUSERSITE"] = "1"
    return env


def run_python_sandboxed(
    root: Path,
    code: str,
    *,
    timeout_seconds: int = 30,
    memory_mb: int = 512,
    use_container: bool = False,
    network_enabled: bool = False,
) -> str:
    """Executa código Python isolado no workspace, sem expor chaves do ambiente."""
    root_resolved = root.resolve()
    root_resolved.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(
        "w", suffix=".py", dir=root_resolved, delete=False, encoding="utf-8"
    ) as f:
        f.write(code)
        script_path = Path(f.name)

    try:
        if use_container and shutil.which("docker"):
            cmd = [
                "docker",
                "run",
                "--rm",
                f"--memory={memory_mb}m",
                "--cpus=1",
                "-v",
                f"{root_resolved}:/workspace",
                "-w",
                "/workspace",
            ]
            if not network_enabled:
                cmd.extend(["--network", "none"])
            cmd.extend(["python:3.11-slim", "python", "-I", script_path.name])
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            return (r.stdout + r.stderr)[-6000:] or "(sem saída)"

        r = subprocess.run(
            [sys.executable, "-I", str(script_path)],
            cwd=root_resolved,
            env=_sanitized_env(),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return (r.stdout + r.stderr)[-6000:] or "(sem saída)"
    except subprocess.TimeoutExpired:
        return f"Erro: tempo limite de {timeout_seconds}s excedido."
    finally:
        script_path.unlink(missing_ok=True)
