"""Testes offline: usam um cliente falso, sem chamar a API."""
import json
import os
from types import SimpleNamespace as NS

import pytest

from osquestreis import Agent, Orchestrator, OsquestreisError, builtin_tools, tool


def texto(t):
    return NS(content=[NS(type="text", text=t)], stop_reason="end_turn")


class ClienteFalso:
    """Responde conforme o 'system' do agente que chamou."""

    def __init__(self, plano=None, veredito="APROVADO"):
        self.plano = plano or []
        self.veredito = veredito
        self.chamadas = []
        self.messages = self

    def create(self, **kw):
        self.chamadas.append(kw["system"])
        s = kw["system"]
        if "planejador" in s:
            return texto("```json\n" + json.dumps(self.plano) + "\n```")
        if "roteador" in s:
            return texto('{"agente": "a"}')
        if "consolidador" in s:
            return texto("FINAL")
        if "revisor" in s:
            return texto(self.veredito)
        return texto("saida:" + s)


def agentes():
    return [
        Agent("a", "faz A", "sou A"),
        Agent("b", "faz B", "sou B"),
        Agent("rev", "revisa", "sou revisor"),
    ]


def orq(cliente, ags=None, **kw):
    return Orchestrator(ags or agentes(), client=cliente, verbose=False, **kw)


@pytest.fixture(autouse=True)
def pasta_temp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_plano_com_paralelismo_e_dependencia():
    plano = [
        {"id": "s1", "agente": "a", "tarefa": "x", "depends_on": []},
        {"id": "s2", "agente": "b", "tarefa": "y", "depends_on": []},
        {"id": "s3", "agente": "a", "tarefa": "z", "depends_on": ["s1", "s2"]},
    ]
    r = orq(ClienteFalso(plano)).run("objetivo")
    assert r["final"] == "FINAL"
    assert set(r["resultados"]) == {"s1", "s2", "s3"}
    assert os.path.exists(r["arquivo_log"])


def test_agente_inexistente_no_plano():
    plano = [{"id": "s1", "agente": "fantasma", "tarefa": "x"}]
    with pytest.raises(OsquestreisError):
        orq(ClienteFalso(plano)).run("objetivo")


def test_dependencia_circular():
    plano = [
        {"id": "s1", "agente": "a", "tarefa": "x", "depends_on": ["s2"]},
        {"id": "s2", "agente": "a", "tarefa": "y", "depends_on": ["s1"]},
    ]
    with pytest.raises(OsquestreisError):
        orq(ClienteFalso(plano)).run("objetivo")


def test_modo_route_e_pipeline():
    r = orq(ClienteFalso()).run("tarefa", mode="route")
    assert r["final"] == "saida:sou A"
    r = orq(ClienteFalso()).run("tarefa", mode="pipeline", pipeline=["a", "b"])
    assert [p["agent"] for p in r["plano"]] == ["a", "b"]


def test_loop_de_revisao_reprovando_ate_o_limite():
    ags = agentes()
    ags[0].reviewed_by = "rev"
    cliente = ClienteFalso(veredito="REPROVADO: melhore")
    orq(cliente, ags, max_review_rounds=2).run("t", mode="route")
    assert cliente.chamadas.count("sou revisor") == 2
    assert cliente.chamadas.count("sou A") == 3  # original + 2 correções


def test_ferramentas_e_sandbox(tmp_path):
    ferr = builtin_tools("ws")
    assert "salvo" in ferr["write_file"](path="x/a.txt", content="oi")
    assert ferr["read_file"](path="x/a.txt") == "oi"
    assert "oi" in ferr["run_python"](code="print('oi')")
    with pytest.raises(PermissionError):
        ferr["read_file"](path="../fora.txt")


def test_tool_use_no_agente():
    @tool("Soma dois números")
    def somar(a: int, b: int) -> int:
        return a + b

    class ClienteTool:
        messages = None

        def __init__(self):
            self.messages = self
            self.n = 0

        def create(self, **kw):
            self.n += 1
            if self.n == 1:
                assert kw["tools"][0]["name"] == "somar"
                return NS(content=[NS(type="tool_use", id="t1", name="somar", input={"a": 2, "b": 3})],
                          stop_reason="tool_use")
            ultimo = kw["messages"][-1]["content"][0]
            assert ultimo["content"] == "5"
            return texto("resultado 5")

    ag = Agent("calc", "soma", "sou calc", tools=[somar])
    assert ag.run(ClienteTool(), "m", "2+3") == "resultado 5"


def test_from_config_e_ferramenta_desconhecida(tmp_path):
    cfg = {"agents": [{"name": "x", "description": "d", "system": "s", "tools": ["write_file"]}]}
    (tmp_path / "c.json").write_text(json.dumps(cfg))
    o = Orchestrator.from_config("c.json", client=ClienteFalso(), verbose=False)
    assert "x" in o.agents
    cfg["agents"][0]["tools"] = ["nao_existe"]
    (tmp_path / "c.json").write_text(json.dumps(cfg))
    with pytest.raises(OsquestreisError):
        Orchestrator.from_config("c.json")
