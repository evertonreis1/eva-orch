import json
import re


def extract_json(text: str):
    """Extrai o primeiro JSON (lista ou objeto) de um texto, ignorando cercas ```json."""
    text = re.sub(r"```(?:json)?", "", text).strip()
    candidates = []
    for opener, closer in (("[", "]"), ("{", "}")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            candidates.append((i, j))
    for i, j in sorted(candidates):
        try:
            return json.loads(text[i : j + 1])
        except json.JSONDecodeError:
            continue
    raise ValueError(f"Não encontrei JSON válido na resposta:\n{text[:500]}")


def text_of(response) -> str:
    """Junta os blocos de texto de uma resposta da API."""
    return "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()
