"""Redação de segredos em logs, eventos e respostas do painel."""
from __future__ import annotations

import re
from typing import Any, Iterable

_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]{12,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?)([^\s'\",;}{]{6,})"),
]


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Substitui padrões de chaves de API e segredos conhecidos por [REDIGIDO]."""
    out = text
    for sec in extra_secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDIGIDO]")
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r"\1[REDIGIDO]", out)
        elif pat.groups == 1:
            out = pat.sub(r"\1[REDIGIDO]", out)
        else:
            out = pat.sub("[REDIGIDO]", out)
    return out


def redact_obj(obj: Any, extra_secrets: Iterable[str] = ()) -> Any:
    """Redige segredos recursivamente em strings, listas e dicionários."""
    if isinstance(obj, str):
        return redact_text(obj, extra_secrets)
    if isinstance(obj, list):
        return [redact_obj(x, extra_secrets) for x in obj]
    if isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(w in kl for w in ("api_key", "secret", "password", "authorization")) and isinstance(v, str):
                result[k] = "[REDIGIDO]"
            else:
                result[k] = redact_obj(v, extra_secrets)
        return result
    return obj
