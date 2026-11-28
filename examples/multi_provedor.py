"""Exemplo mínimo multi-provedor em menos de 20 linhas (100% offline com provedores falsos)."""
from osquestreis import Agent, Orchestrator, ProviderScheduler, QuotaTracker, make_fake_provider

p_gemini = make_fake_provider("gemini", "gemini-2.5-flash", tier="A")
p_openai = make_fake_provider("openai", "gpt-4.1-mini", tier="B")
p_local = make_fake_provider("ollama_local", "llama3.1", tier="B", is_local=True)

tracker = QuotaTracker(":memory:", providers=[p_gemini.config, p_openai.config, p_local.config])
scheduler = ProviderScheduler([p_gemini, p_openai, p_local], tracker)

dev = Agent("programador", "Escreve código.", "Você é um engenheiro sênior.")
doc = Agent("redator", "Escreve documentação.", "Você é um redator técnico.")

orq = Orchestrator([dev, doc], scheduler=scheduler, quota_tracker=tracker, verbose=False)
resultado = orq.run("Crie uma função de Fibonacci e documente como usar.")
print(resultado["final"])
print("Provedores usados:", resultado["providers_used"])
