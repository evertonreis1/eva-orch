"""Uso como biblioteca. Rode: ANTHROPIC_API_KEY=... python examples/minimo.py"""
from osquestreis import Agent, Orchestrator, builtin_tools, tool

ferr = builtin_tools("workspace")


@tool("Retorna a data e hora atuais.")
def agora() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


revisor = Agent("revisor", "Revisa criticamente resultados.", "Você é um revisor crítico.")
dev = Agent(
    "programador", "Escreve e testa código.", "Você é um engenheiro sênior.",
    tools=[ferr["write_file"], ferr["run_python"], agora], reviewed_by="revisor",
)
redator = Agent("redator", "Escreve documentação.", "Você é um redator técnico.", tools=[ferr["write_file"]])

orq = Orchestrator([dev, revisor, redator], workspace="workspace")
resultado = orq.run("Crie um script que calcula fibonacci e documente como usar.")
print(resultado["final"])
