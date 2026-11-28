"""Ferramentas próprias.

Referencie no eva-orch.json com:  "tools_module": "examples/minhas_ferramentas.py"
e use os nomes nas listas "tools" dos agentes.
"""
from eva_orch import tool


@tool("Converte reais para dólares com a cotação informada.")
def brl_para_usd(valor: float, cotacao: float) -> str:
    return f"{valor / cotacao:.2f} USD"
