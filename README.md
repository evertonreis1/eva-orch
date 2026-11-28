# eva-orch

Orquestrador de agentes de IA multi-provedor em Python (pacote `eva_orch`). Planeja objetivos em grafos de tarefas paralelas (DAG), delega cada etapa a agentes especializados, rastreia uso e cotas por janela em SQLite, alterna dinamicamente entre provedores oficiais e modelos locais com failover transparente, e expõe o estado operacional em um painel web local em tempo real.

## Painel web em tempo real

![Painel web do eva-orch](docs/dashboard.png)

Suba o painel e o proxy OpenAI-compatível com um único comando (`eva-orch up --demo`) e acesse `http://127.0.0.1:8765/`.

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

- **Proxy local OpenAI-compatível (`/v1/chat/completions` e `/v1/models`) + zero-config (`eva-orch up`)**: aponte Cursor, Cline, Continue, Aider, Open WebUI ou o SDK da OpenAI para `http://127.0.0.1:8765/v1` usando modelos virtuais (`eva-auto`, `eva-free`, `eva-private`, `eva-best`, `eva-cheap`) e ganhe rodízio de cotas, failover automático e painel em tempo real sem alterar seu código.
- **Multi-provedor por APIs oficiais**: adaptadores para Anthropic, OpenAI, Google Gemini (SDKs opcionais), Ollama local e endpoints OpenAI-compatíveis, além de `FakeProvider` scriptável para testes offline.
- **Rastreamento de cotas e reserva atômica**: janelas configuráveis (minuto, hora, dia, semana, mês ou personalizada), reserva de segurança, reserva atômica sob concorrência, alertas em 70/85/95% e reconciliação automática via APIs oficiais de uso/cobrança (`UsageReconciler`). Todo valor exibido carrega selo de confiança (`exato`, `da_api`, `estimado` ou `manual`).
- **Agendamento e modo gratuito**: estratégias `aproveitar-cota`, `somente-gratuito`, `gratuito-depois-pago`, `rodizio-por-tempo`, `rodizio-ponderado`, `prioridade-com-fallback`, `menor-custo`, `melhor-qualidade` e `fixo`. Camada paga só é usada mediante confirmação explícita e orçamento pago positivo.
- **Resiliência, streaming e retomada**: streaming real de tokens (`StreamChunk`) transmitido via SSE para o painel, histórico neutro para troca de provedor no meio de laços de ferramentas, circuit breaker por provedor, checkpoints em SQLite por etapa, `resume` e `--auto-resume` após renovação de cota.
- **Calibração empírica viva, detecção de drift e testes canário em sombra (`CalibrationEngine`)**: mede automaticamente, em produção real, a taxa de aprovação em 1ª passada, nota da rubrica de revisão e multiplicador de retrabalho por `(provedor, modelo, agente)`, retroalimentando o agendador, alertando quando um provedor degrada silenciosamente (`model_drift_detected`) e comparando modelos gratuitos/locais em sombra para recomendar promoções seguras (`PROMOVER` vs `MANTER_PRIMARIO`).
- **Ferramentas e MCP nativo**: decorator `@tool`, ferramentas de workspace confinadas e suporte a servidores MCP (`stdio` ou HTTP JSON-RPC) declarados diretamente em `mcp_servers` no `eva-orch.json`.
- **Segurança e privacidade**: confinamento de workspace (bloqueio de path traversal e symlinks), execução Python isolada, controle humano-no-circuito, redação de segredos em logs/painel, verificação de `Host` no servidor local e bloqueio de provedores que treinam com dados (ou política desconhecida) para tarefas `interno` e `confidencial`.
- **Painel web local**: FastAPI em `127.0.0.1` com token, streaming de tokens e eventos via SSE, visão geral por provedor, camada gratuita, agentes e explicabilidade de decisões, linha do tempo de rodízio, DAG de execução, custos, configuração com modo sombra e exportação de relatórios (Markdown/HTML).

## Instalação

Requer Python 3.10+.

```bash
pip install eva-orch              # nucleo + Ollama + OpenAI-compat + painel web
pip install "eva-orch[all]"       # todos os provedores oficiais + keyring
```

Ou a partir do código-fonte:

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

## Início rápido em 10 segundos (zero-config + Proxy OpenAI)

```bash
eva-orch up --demo    # ou apenas `eva-orch up` para detectar chaves no ambiente e Ollama local
```

Use em qualquer ferramenta compatível com OpenAI (Cursor, Cline, Continue, Aider ou SDK Python):

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8765/v1", api_key="seu-token")
resp = client.chat.completions.create(
    model="eva-free",  # eva-auto | eva-free | eva-private | eva-best | eva-cheap
    messages=[{"role": "user", "content": "Explique o padrao Circuit Breaker em 3 linhas."}],
)
print(resp.choices[0].message.content)
```

## Início rápido via CLI (orquestração de agentes offline)

```bash
eva-orch init --demo
eva-orch run "Crie uma API REST de tarefas e documente" --dry-run
eva-orch run "Crie uma API REST de tarefas e documente"
eva-orch dashboard --demo
```

## Perfil gratuito (3 provedores gratuitos + modelo local)

```bash
eva-orch init --free
eva-orch doctor
eva-orch run "Implemente e documente um utilitario CLI" --free-only
```

Defina suas chaves apenas por variáveis de ambiente (por exemplo, `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) ou keyring do sistema. Revise `eva-orch.json` antes de rodar em produção: preços e limites iniciais vêm marcados como `verified: false` (placeholders) para conferência na documentação oficial de cada provedor.

## Uso como biblioteca

```python
from eva_orch import Agent, Orchestrator, ProviderScheduler, QuotaTracker, make_fake_provider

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
| `eva-orch up [--demo \| --allow-paid]` | Zero-config: detecta chaves/Ollama e sobe Proxy OpenAI (`/v1`) + Painel |
| `eva-orch proxy` | Sobe o Proxy OpenAI (`/v1`) + Painel usando `eva-orch.json` |
| `eva-orch init [--demo \| --free]` | Cria `eva-orch.json` e `workspace/` |
| `eva-orch doctor` | Verifica chaves, saúde dos provedores, relógio UTC e permissões |
| `eva-orch calibrate` | Exibe ranking empírico de qualidade/retrabalho, drift e recomendações canário |
| `eva-orch providers [status \| test]` | Lista estado, cotas e testa conectividade dos provedores |
| `eva-orch quota [show \| set]` | Exibe ou ajusta limites manuais de cota por janela |
| `eva-orch agents` | Lista os agentes configurados, tiers e ferramentas |
| `eva-orch plan "<objetivo>"` | Gera o DAG e simula consumo nas cotas (modo sombra) |
| `eva-orch run "<objetivo>"` | Executa com `--strategy`, `--free-only`, `--budget`, `--dry-run`, `--auto-resume`, `--dashboard` |
| `eva-orch resume <run_id>` | Retoma uma execução pausada a partir do último checkpoint |
| `eva-orch runs` | Lista execuções registradas em SQLite |
| `eva-orch report <run_id>` | Exporta relatório da execução em Markdown ou HTML |
| `eva-orch dashboard` | Sobe o painel web local em `http://127.0.0.1:8765` |

## Conformidade e limites conhecidos

- **Apenas APIs oficiais**: o projeto não automatiza interfaces web de chat nem extrai sessões/cookies.
- **Proibição de múltiplas contas para contornar limites**: `permite_varias_chaves` é `false` por padrão; configurações com chaves duplicadas do mesmo provedor em nuvem são recusadas automaticamente, exigindo opt-in explícito apenas quando permitido pelos termos do provedor.
- **Limites de medição**: assinaturas de chat de consumidor não expõem uso via API, e nem todos os provedores retornam cota diária/mensal em headers. Nesses casos, o consumo é rastreado localmente com selo `estimado` ou `manual`.
- **Qualidade de modelos menores**: agentes críticos exigem tier mínimo; caso apenas modelos inferiores estejam disponíveis, a execução pausa com `QualityDegradationError` em vez de degradar silenciosamente.

## Desenvolvimento e testes

```bash
ruff check eva_orch tests
mypy eva_orch
pytest --cov=eva_orch --cov-report=term-missing
```

## Contribuindo

Contribuições são muito bem-vindas. Este projeto é open source e aberto a colaboração da comunidade — seja reportando bugs, sugerindo melhorias, criando novos adaptadores de provedores, estratégias de agendamento, integrações MCP, testes ou melhorias na documentação.

Para contribuir:
1. Abra uma issue descrevendo a ideia ou o problema, ou escolha uma issue existente.
2. Faça um fork do repositório e crie uma branch para a sua mudança.
3. Garanta que `ruff`, `mypy` e `pytest` passem 100% offline.
4. Envie um Pull Request seguindo o guia em [CONTRIBUTING.md](CONTRIBUTING.md).

## Licença

Distribuído sob a licença [MIT](LICENSE).
