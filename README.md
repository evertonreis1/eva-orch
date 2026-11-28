# osquestreis

Orquestrador de agentes de IA **multi-provedor** em Python: planeja objetivos em DAGs paralelos, delega cada tarefa ao agente especializado certo, acompanha o consumo e os limites de cada provedor (Anthropic/Claude, OpenAI/GPT, Google/Gemini, Ollama local e qualquer endpoint OpenAI-compatível), **alterna dinamicamente entre provedores para aproveitar cotas antes de expirarem** com failover transparente, e exibe tudo em um **painel web local em tempo real**.

---

## Arquitetura

```mermaid
flowchart TD
    U[Usuário / CLI / Biblioteca] --> O[Orchestrator DAG + Checkpoints]
    O --> A[Agentes Especializados + Histórico Neutro]
    A --> S[Provider Scheduler\nFiltro Duro + Pontuação + 7 Estratégias]
    S --> CB[Circuit Breaker + Backoff]
    S --> Q[Quota Tracker SQLite\nJanelas + Reserva + Reconciliação]
    S --> P1[Anthropic]
    S --> P2[OpenAI]
    S --> P3[Gemini]
    S --> P4[Ollama Local]
    S --> P5[OpenAI-Compat]
    O --> SEC[Segurança: Sandbox + Políticas + HITL + Redação]
    O --> EB[EventBus SSE]
    Q --> EB
    S --> EB
    EB --> D[Painel Web FastAPI\n127.0.0.1 + Token]
```

---

## Instalação

Requer **Python 3.10+**. Os SDKs de provedores são opcionais (extras de instalação):

```bash
cd osquestreis
pip install -e .                  # núcleo + Ollama + OpenAI-compat + painel web
pip install -e ".[anthropic]"     # adiciona SDK oficial Anthropic
pip install -e ".[openai]"        # adiciona SDK oficial OpenAI
pip install -e ".[gemini]"        # adiciona SDK oficial Google Gemini
pip install -e ".[all]"           # todos os provedores + keyring
pip install -e ".[dev]"           # pytest, pytest-cov, mypy, ruff
```

---

## Exemplo de 5 minutos (100% offline, sem nenhuma chave)

Em 3 comandos você cria o projeto demo, abre o painel e executa um objetivo usando provedores simulados:

```bash
osquestreis init --demo
osquestreis run "Crie uma API REST de tarefas e documente" --dry-run
osquestreis run "Crie uma API REST de tarefas e documente"
```

Para ver o painel web em tempo real (somente `127.0.0.1` com token):

```bash
osquestreis dashboard --demo
# ou junto com uma execução:
osquestreis run "Crie um script de fibonacci" --demo --dashboard
```

### Uso como biblioteca (multi-provedor em < 20 linhas)

Veja [examples/multi_provedor.py](examples/multi_provedor.py):

```python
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
```

---

## Tutorial: configurar 3 provedores + 1 local e ver o rodízio no painel

1. Gere o arquivo de configuração padrão:
   ```bash
   osquestreis init
   ```
2. Defina **suas próprias chaves oficiais** nas variáveis de ambiente (nunca salve no arquivo JSON):
   ```powershell
   $env:ANTHROPIC_API_KEY="sua-chave-anthropic"
   $env:OPENAI_API_KEY="sua-chave-openai"
   $env:GEMINI_API_KEY="sua-chave-gemini"
   ```
3. Revise `osquestreis.json`: os preços e limites iniciais vêm marcados como `verified: false` / `pricing_verified: false` (**placeholders**). Ajuste conforme a documentação oficial e sua cota real.
4. Verifique conectividade e cotas:
   ```bash
   osquestreis providers status
   osquestreis providers test
   ```
5. Suba o painel (`osquestreis dashboard`) e acompanhe:
   - **Visão Geral**: cartões por provedor com estado (🟢/🟡/🟠/🔴/⚪), barras de janela com marcação da reserva de segurança, selo de confiança, contagem regressiva e projeção.
   - **Agentes**: tarefas ativas e explicabilidade de cada decisão (pontuação de cada candidato ao clicar).
   - **Linha do Tempo**: faixa horizontal de rodízio, trocas e failovers com zoom.
   - **Execução & DAG**: grafo de passos, status, retomada e exportação de relatório (Markdown/HTML).
   - **Custos & Consumo** e **Configuração** com pré-visualização em modo sombra.

---

## Conceitos Principais

### Selos de confiança (honestidade sobre os números)
Todo número de uso/cota exibido na CLI e no painel carrega um selo explícito:
- **`exato`**: medição exata (ex.: contagem de tokens retornada pelo Ollama local).
- **`da_api`**: obtido diretamente de headers oficiais (`anthropic-ratelimit-*`, `x-ratelimit-*`) ou campos `usage` da resposta da API.
- **`estimado`**: calculado localmente (ex.: heurística de tokens ou custo com preços de tabela).
- **`manual`**: cota configurada manualmente pelo usuário (ex.: teto diário/mensal definido por você).

Quando uma fonte mais confiável chega, o `QuotaTracker` reconcilia a contagem local e registra o desvio em SQLite.

### Estratégias de agendamento (`--strategy`)
- `aproveitar-cota` (padrão): prioriza cotas com grande saldo restante e renovação próxima (*use-it-or-lose-it*) + ritmo de queima (*burn-down*).
- `somente-gratuito` (`--free-only`): usa exclusivamente camadas `gratuita` e `local`, nunca gasta em provedores pagos.
- `gratuito-depois-pago`: encadeia camadas gratuitas e modelo local; só usa camada paga se `free_mode.paid_confirmed=true` e `budget.paid_budget_usd > 0`.
- `rodizio-por-tempo`: alterna provedores em janelas de tempo configuráveis (ex.: 60 min cada).
- `rodizio-ponderado`: distribui proporcionalmente ao peso (`weight`) de cada provedor.
- `prioridade-com-fallback`: segue `priority` fixa, fazendo failover automático em caso de erro/limite.
- `menor-custo`: escolhe o modelo elegível mais barato.
- `melhor-qualidade`: escolhe o maior tier disponível.
- `fixo`: fixa em um provedor específico.

### Modo gratuito (custo zero) e privacidade
- Gere o perfil pronto com `osquestreis init --free` (3 provedores com camada gratuita via API + 1 modelo local Ollama, todos os limites marcados como `verified: false` para conferência na documentação oficial).
- **Privacidade**: cada provedor declara `treina_com_seus_dados` (`verdadeiro`, `falso` ou `desconhecido`). Por segurança, `desconhecido` conta como `verdadeiro`: tarefas `interno` e `confidencial` nunca são enviadas a provedores que treinam com dados.
- **Reserva atômica**: o `QuotaTracker` reserva tokens estimados antes de cada chamada e libera/ajusta após a resposta, evitando gasto duplo sob concorrência.
- **Conformidade (`permite_varias_chaves`)**: o padrão é `false` — configurações com chaves duplicadas do mesmo provedor em nuvem são recusadas automaticamente. Só pode ser ativado por opt-in explícito quando permitido pelos termos do provedor.
- **Diagnóstico**: rode `osquestreis doctor` para verificar chaves, saúde dos provedores, Ollama local, relógio UTC e permissões do workspace.

### Checkpoints e retomada automática
Cada passo concluído gera um checkpoint em `.osquestreis/state.db`. Se todas as cotas esgotarem, a execução pausa (`paused_quota`), informa o próximo horário de renovação e pode ser retomada com `osquestreis resume <run_id>` — ou automaticamente com `--auto-resume`.

---

## Segurança e Políticas de Dados

- **Somente APIs oficiais**: nunca automatiza interfaces web de chat nem extrai cookies/sessões.
- **Políticas de sensibilidade**: tarefas marcadas como `confidencial` nunca são enviadas a provedores externos (apenas provedores locais como `ollama_local` que incluam `confidencial` em `allowed_sensitivities`).
- **Sandbox**: ferramentas de arquivo bloqueiam path traversal (`../`) e symlinks que escapem do `workspace/`. `run_python` roda isolado (`python -I`, sem variáveis `*_API_KEY`/`*_TOKEN`, com timeout e suporte opcional a Docker `--network none`).
- **Humano no circuito**: modo padrão `confirmar-acoes-perigosas` pede aprovação antes de `write_file` e `run_python` (configurável para `auto` ou `confirmar-tudo`).
- **Anti-prompt-injection**: resultados de ferramentas são delimitados em `<dados_nao_confiaveis>`.
- **Redação de segredos**: chaves e tokens são redigidos automaticamente em logs, eventos e painel.

---

## Limites da Abordagem e Conformidade

- **Planos de chat de consumidor** (ex.: assinaturas web) geralmente **não expõem** saldo de uso via API oficial. Para esses casos, configure uma cota manual (`confidence: "manual"`) e acompanhe o consumo estimado localmente.
- **Headers de rate limit**: nem todos os provedores/endpoints expõem cota mensal/diária restante via API (muitos expõem apenas RPM/TPM da janela corrente). O sistema nunca inventa números: exibe o que a API retorna como `da_api` e o restante como `estimado`/`manual`.
- **Rodízio de contas**: o rodízio foi projetado para alternar entre **provedores diferentes** (ou projetos legitimamente do mesmo usuário permitidos pelos termos do provedor, via opt-in `allow_multi_key_same_provider`). É proibido usar múltiplas contas gratuitas do mesmo provedor para burlar limites.
- **Preços e modelos**: os valores em `default_config.json` são placeholders não verificados (`pricing_verified: false`) e devem ser conferidos na documentação oficial de cada provedor.

---

## Extensibilidade (Plugins)

- **Novo provedor**: implemente `ProviderAdapter` e registre com `@register_provider("meu_provedor")` — sem alterar o núcleo.
- **Nova estratégia**: registre com `register_strategy("minha_estrategia", fn)`.
- **Nova ferramenta**: use `@tool("descrição")` ou `mcp_tool_adapter(...)`.
- **Hooks**: use `PluginManager` ou entry points `osquestreis.plugins`.

---

## Testes, Qualidade e CI

```bash
pip install -e ".[dev]"
pytest --cov=osquestreis --cov-report=term-missing
mypy osquestreis
ruff check osquestreis tests
```

Toda a suíte roda 100% offline usando `FakeProvider` e `FakeClock` em poucos segundos.

---

## Solução de Problemas

- **Erro 401 no painel**: passe o token no header `Authorization: Bearer <token>` ou na query `?token=<token>` (ao abrir `/` no navegador local, o token é injetado automaticamente).
- **`QualityDegradationError`**: um agente crítico exigiu tier `A` e só há modelos `B`/`C` livres. Aguarde a renovação da cota ou habilite `allow_quality_degradation: true` explicitamente.
- **SDK não instalado**: instale o extra correspondente (`pip install -e ".[anthropic]"`, `.[openai]`, `.[gemini]`).

---

## Roadmap

- Streaming de tokens em tempo real direto para o painel web via SSE.
- Suporte a endpoints oficiais de billing/usage da OpenAI e Anthropic com reconciliação periódica automática.
- Integração nativa com clientes MCP via stdio/SSE.
- Notificações desktop nativas e alertas por webhook configuráveis na UI.
