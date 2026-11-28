# eva-orch

Orquestrador de agentes de IA multi-provedor em Python (pacote `osquestreis`). Planeja objetivos em grafos de tarefas paralelas (DAG), delega cada etapa a agentes especializados, rastreia uso e cotas por janela em SQLite, alterna dinamicamente entre provedores oficiais e modelos locais com failover transparente, e expõe o estado operacional em um painel web local em tempo real.

## Arquitetura

```mermaid
flowchart TD
    U[CLI / Biblioteca / API HTTP] --> O[Orchestrator DAG + Checkpoints]
    O --> A[Agentes Especializados + Historico Neutro]
    A --> S[Provider Scheduler]
    S --> CB[Circuit Breaker + Backoff]
    S --> Q[Quota Tracker SQLite]
    S --> P1[Anthropic]
    S --> P2[OpenAI]
    S --> P3[Gemini]
    S --> P4[Ollama Local]
    S --> P5[OpenAI-Compat]
    O --> SEC[Sandbox + Politicas + HITL + Redacao]
    O --> EB[EventBus SSE]
    Q --> EB
    S --> EB
    EB --> D[Painel Web FastAPI - 127.0.0.1]
```

## Principais recursos

- **Multi-provedor por APIs oficiais**: adaptadores para Anthropic, OpenAI, Google Gemini (SDKs opcionais), Ollama local e endpoints OpenAI-compatíveis, além de `FakeProvider` scriptável para testes offline.
- **Rastreamento de cotas e reserva atômica**: janelas configuráveis (minuto, hora, dia, semana, mês ou personalizada), reserva de segurança, reserva atômica sob concorrência, alertas em 70/85/95% e reconciliação de desvios. Todo valor exibido carrega selo de confiança (`exato`, `da_api`, `estimado` ou `manual`).
- **Agendamento e modo gratuito**: estratégias `aproveitar-cota`, `somente-gratuito`, `gratuito-depois-pago`, `rodizio-por-tempo`, `rodizio-ponderado`, `prioridade-com-fallback`, `menor-custo`, `melhor-qualidade` e `fixo`. Camada paga só é usada mediante confirmação explícita e orçamento pago positivo.
- **Resiliência e retomada**: histórico neutro para troca de provedor no meio de laços de ferramentas, circuit breaker por provedor, checkpoints em SQLite por etapa, `resume` e `--auto-resume` após renovação de cota.
- **Segurança e privacidade**: confinamento de workspace (bloqueio de path traversal e symlinks), execução Python isolada, controle humano-no-circuito, redação de segredos em logs/painel, verificação de `Host` no servidor local e bloqueio de provedores que treinam com dados (ou política desconhecida) para tarefas `interno` e `confidencial`.
- **Painel web local**: FastAPI em `127.0.0.1` com token, atualizações SSE, visão geral por provedor, camada gratuita, agentes e explicabilidade de decisões, linha do tempo de rodízio, DAG de execução, custos, configuração com modo sombra e exportação de relatórios (Markdown/HTML).

## Instalação

Requer Python 3.10+.

```bash
git clone https://github.com/evertonreis1/eva-orch.git
cd eva-orch

pip install -e .                  # nucleo + Ollama + OpenAI-compat + painel web
pip install -e ".[anthropic]"     # SDK oficial Anthropic
pip install -e ".[openai]"        # SDK oficial OpenAI
pip install -e ".[gemini]"        # SDK oficial Google Gemini
pip install -e ".[all]"           # todos os provedores + keyring
pip install -e ".[dev]"           # pytest, pytest-cov, mypy, ruff
```

## Início rápido (demo offline, sem chaves)

```bash
osquestreis init --demo
osquestreis run "Crie uma API REST de tarefas e documente" --dry-run
osquestreis run "Crie uma API REST de tarefas e documente"
osquestreis dashboard --demo
```

## Perfil gratuito (3 provedores gratuitos + modelo local)

```bash
osquestreis init --free
osquestreis doctor
osquestreis run "Implemente e documente um utilitario CLI" --free-only
```

Defina suas chaves apenas por variáveis de ambiente (por exemplo, `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) ou keyring do sistema. Revise `osquestreis.json` antes de rodar em produção: preços e limites iniciais vêm marcados como `verified: false` (placeholders) para conferência na documentação oficial de cada provedor.

## Uso como biblioteca

```python
from osquestreis import Agent, Orchestrator, ProviderScheduler, QuotaTracker, make_fake_provider

p_gemini = make_fake_provider("gemini", "gemini-2.5-flash", tier="A", camada="gratuita")
p_openai = make_fake_provider("openai", "gpt-4.1-mini", tier="B", camada="gratuita")
p_local = make_fake_provider("ollama_local", "llama3.1", tier="B", is_local=True)

tracker = QuotaTracker(":memory:", providers=[p_gemini.config, p_openai.config, p_local.config])
scheduler = ProviderScheduler([p_gemini, p_openai, p_local], tracker)

dev = Agent("programador", "Escreve codigo.", "Voce e um engenheiro senior.")
doc = Agent("redator", "Escreve documentacao.", "Voce e um redator tecnico.")

orq = Orchestrator([dev, doc], scheduler=scheduler, quota_tracker=tracker, verbose=False)
resultado = orq.run("Crie uma funcao de Fibonacci e documente como usar.")
print(resultado["final"])
```

## Comandos CLI

| Comando | Descrição |
|---|---|
| `osquestreis init [--demo \| --free]` | Cria `osquestreis.json` e `workspace/` |
| `osquestreis doctor` | Verifica chaves, saúde dos provedores, relógio UTC e permissões |
| `osquestreis providers [status \| test]` | Lista estado, cotas e testa conectividade dos provedores |
| `osquestreis quota [show \| set]` | Exibe ou ajusta limites manuais de cota por janela |
| `osquestreis agents` | Lista os agentes configurados, tiers e ferramentas |
| `osquestreis plan "<objetivo>"` | Gera o DAG e simula consumo nas cotas (modo sombra) |
| `osquestreis run "<objetivo>"` | Executa com `--strategy`, `--free-only`, `--budget`, `--dry-run`, `--auto-resume`, `--dashboard` |
| `osquestreis resume <run_id>` | Retoma uma execução pausada a partir do último checkpoint |
| `osquestreis runs` | Lista execuções registradas em SQLite |
| `osquestreis report <run_id>` | Exporta relatório da execução em Markdown ou HTML |
| `osquestreis dashboard` | Sobe o painel web local em `http://127.0.0.1:8765` |

## Conformidade e limites conhecidos

- **Apenas APIs oficiais**: o projeto não automatiza interfaces web de chat nem extrai sessões/cookies.
- **Proibição de múltiplas contas para contornar limites**: `permite_varias_chaves` é `false` por padrão; configurações com chaves duplicadas do mesmo provedor em nuvem são recusadas automaticamente, exigindo opt-in explícito apenas quando permitido pelos termos do provedor.
- **Limites de medição**: assinaturas de chat de consumidor não expõem uso via API, e nem todos os provedores retornam cota diária/mensal em headers. Nesses casos, o consumo é rastreado localmente com selo `estimado` ou `manual`.
- **Qualidade de modelos menores**: agentes críticos exigem tier mínimo; caso apenas modelos inferiores estejam disponíveis, a execução pausa com `QualityDegradationError` em vez de degradar silenciosamente.

## Desenvolvimento e testes

```bash
ruff check osquestreis tests
mypy osquestreis
pytest --cov=osquestreis --cov-report=term-missing
```

## Licença

Distribuído sob a licença [MIT](LICENSE). Consulte [CONTRIBUTING.md](CONTRIBUTING.md) para contribuir.
