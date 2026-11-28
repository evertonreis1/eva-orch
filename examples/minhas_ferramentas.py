"""Ferramentas próprias.

Referencie no osquestreis.json com:  "tools_module": "examples/minhas_ferramentas.py"
e use os nomes nas listas "tools" dos agentes.
"""
from osquestreis import tool


@tool("Converte reais para dólares com a cotação informada.")
def brl_para_usd(valor: float, cotacao: float) -> str:
    return f"{valor / cotacao:.2f} USD"
