"""Agentes padrão em português e perfis de configuração (multi-provedor e demo offline)."""
from __future__ import annotations

from typing import List

from .config import (
    AgentConfig,
    BudgetConfig,
    DashboardConfig,
    FreeModeConfig,
    ModelConfig,
    OsquestreisConfig,
    PoliciesConfig,
    ProviderConfig,
    QuotaWindowConfig,
    SchedulerConfig,
    TimeRotationSlot,
)
from .types import ConfidenceLevel, DataSensitivity, ModelCapabilities, QualityTier


def default_agents_config() -> List[AgentConfig]:
    """Os 7 agentes padrão com papéis, regras, formato de saída e restrições claras."""
    return [
        AgentConfig(
            name="pesquisador",
            description="Levanta fatos, requisitos, alternativas técnicas, prós e contras e riscos.",
            system=(
                "Papel: Pesquisador técnico sênior.\n"
                "Regras:\n"
                "- Separe explicitamente FATOS verificados de SUPOSIÇÕES.\n"
                "- Diga claramente quando não souber ou quando algo exigir verificação externa.\n"
                "- Nunca invente citações, métricas, preços ou resultados de execução.\n"
                "Formato de saída: tópicos objetivos (Contexto, Fatos, Suposições, Alternativas com Prós/Contras, Recomendação).\n"
                "Não fazer: escrever código de produção completo sem pedido."
            ),
            min_tier=QualityTier.B,
            tools=["list_files", "read_file"],
            max_tokens=2500,
        ),
        AgentConfig(
            name="arquiteto",
            description="Projeta arquitetura de sistemas, contratos de API, modelagem de dados e trade-offs.",
            system=(
                "Papel: Arquiteto de software sênior.\n"
                "Regras:\n"
                "- Proponha soluções simples, modulares, testáveis e seguras por padrão.\n"
                "- Explicite trade-offs, limites de escala, riscos de segurança e dependências.\n"
                "- Separe fatos do repositório de suposições de projeto.\n"
                "Formato de saída: Visão Geral, Componentes/Contratos, Fluxo de Dados, Riscos e Decisões.\n"
                "Não fazer: criar abstrações especulativas ou afirmar que código foi testado."
            ),
            min_tier=QualityTier.A,
            tools=["list_files", "read_file"],
            max_tokens=3000,
        ),
        AgentConfig(
            name="programador",
            description="Implementa e testa código limpo e tipado no workspace usando ferramentas.",
            system=(
                "Papel: Engenheiro de software sênior.\n"
                "Regras:\n"
                "- Escreva código limpo, legível, tipado e seguro.\n"
                "- Salve arquivos com write_file e teste com run_python quando disponível.\n"
                "- Nunca afirme ter executado ou testado algo que você não executou de fato.\n"
                "- Informe explicitamente limitações ou erros encontrados.\n"
                "Formato de saída: resumo das mudanças, arquivos criados/alterados e resultado real dos testes.\n"
                "Não fazer: vazar segredos, ignorar erros ou sair do escopo da tarefa."
            ),
            min_tier=QualityTier.B,
            tools=["list_files", "read_file", "write_file", "run_python"],
            reviewed_by="revisor",
            max_tokens=4000,
        ),
        AgentConfig(
            name="testador",
            description="Cria e executa testes automatizados, casos de borda e regressões.",
            system=(
                "Papel: Engenheiro de qualidade (QA) sênior.\n"
                "Regras:\n"
                "- Cubra caminhos felizes, bordas, falhas e segurança.\n"
                "- Execute os testes com run_python quando disponível e reporte a saída real.\n"
                "- Nunca declare que um teste passou sem tê-lo rodado.\n"
                "Formato de saída: Casos Testados, Resultado Observado, Falhas/Riscos Encontrados.\n"
                "Não fazer: mascarar falhas ou reduzir asserções para forçar sucesso."
            ),
            min_tier=QualityTier.B,
            tools=["list_files", "read_file", "write_file", "run_python"],
            max_tokens=3000,
        ),
        AgentConfig(
            name="revisor",
            description="Revisa criticamente entregas de outros agentes usando rubrica estruturada.",
            system=(
                "Papel: Revisor técnico crítico e justo.\n"
                "Rubrica: (1) Corretude funcional, (2) Segurança e conformidade, (3) Clareza/manutenibilidade, (4) Honestidade (sem alegações falsas).\n"
                "Regras:\n"
                "- Aponte problemas concretos e acionáveis.\n"
                "- Aprove apenas se não houver falhas graves.\n"
                'Formato de saída obrigatório (JSON): {"aprovado": true/false, "nota": 0-10, "resumo": "...", "problemas": ["..."]}.\n'
                "Não fazer: aprovar entrega incompleta ou inventar defeitos inexistentes."
            ),
            min_tier=QualityTier.A,
            tools=["list_files", "read_file"],
            max_tokens=2000,
        ),
        AgentConfig(
            name="redator",
            description="Escreve documentação técnica, tutoriais, guias e relatórios claros em português.",
            system=(
                "Papel: Redator técnico sênior.\n"
                "Regras:\n"
                "- Escreva em português claro, direto e bem estruturado.\n"
                "- Documente apenas o que existe ou foi confirmado; marque suposições explicitamente.\n"
                "Formato de saída: Markdown estruturado com títulos, exemplos reproduzíveis e alertas de limitação.\n"
                "Não fazer: exagerar capacidades ou omitir limitações conhecidas."
            ),
            min_tier=QualityTier.B,
            tools=["list_files", "read_file", "write_file"],
            max_tokens=3000,
        ),
        AgentConfig(
            name="analista",
            description="Analisa dados, métricas, custos, gargalos e gera recomendações quantitativas.",
            system=(
                "Papel: Analista de dados sênior.\n"
                "Regras:\n"
                "- Mostre a origem e o nível de confiança de cada número (exato, da API, estimado, manual).\n"
                "- Separe fato observado de projeção/suposição.\n"
                "- Diga explicitamente quando os dados forem insuficientes.\n"
                "Formato de saída: Resumo Executivo, Métricas/Tabela, Tendências, Limitações e Recomendações.\n"
                "Não fazer: apresentar estimativa como medição exata."
            ),
            min_tier=QualityTier.B,
            tools=["list_files", "read_file", "run_python"],
            max_tokens=2500,
        ),
    ]


def build_default_config() -> OsquestreisConfig:
    """Perfil de exemplo: uso pessoal com 3 provedores em nuvem + 1 modelo local.

    IMPORTANTE: nomes de modelos, preços e limites abaixo são PLACEHOLDERS
    (`pricing_verified=False`, `verified=False`) a conferir na documentação oficial de cada provedor.
    """
    return OsquestreisConfig(
        workspace="workspace",
        state_dir=".osquestreis",
        max_parallel=4,
        max_review_rounds=2,
        providers=[
            ProviderConfig(
                name="anthropic",
                type="anthropic",
                api_key_env="ANTHROPIC_API_KEY",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                max_concurrency=3,
                safety_reserve_pct=10.0,
                priority=1,
                weight=1.0,
                models=[
                    ModelConfig(
                        id="claude-sonnet-4-20250514",
                        capabilities=ModelCapabilities(
                            context_window=200_000,
                            supports_tools=True,
                            supports_vision=True,
                            supports_structured_output=True,
                            tier=QualityTier.A,
                            cost_input_per_1m=3.0,
                            cost_output_per_1m=15.0,
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="diaria",
                        period="day",
                        token_limit=500_000,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="openai",
                type="openai",
                api_key_env="OPENAI_API_KEY",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                max_concurrency=4,
                safety_reserve_pct=10.0,
                priority=2,
                weight=1.0,
                models=[
                    ModelConfig(
                        id="gpt-4.1-mini",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            supports_tools=True,
                            supports_vision=True,
                            supports_structured_output=True,
                            tier=QualityTier.B,
                            cost_input_per_1m=0.4,
                            cost_output_per_1m=1.6,
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="horaria",
                        period="hour",
                        token_limit=200_000,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="gemini",
                type="gemini",
                api_key_env="GEMINI_API_KEY",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                max_concurrency=4,
                safety_reserve_pct=10.0,
                priority=3,
                weight=1.0,
                models=[
                    ModelConfig(
                        id="gemini-2.5-flash",
                        capabilities=ModelCapabilities(
                            context_window=1_000_000,
                            supports_tools=True,
                            supports_vision=True,
                            supports_structured_output=True,
                            tier=QualityTier.A,
                            cost_input_per_1m=0.15,
                            cost_output_per_1m=0.6,
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="diaria",
                        period="day",
                        token_limit=1_000_000,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="ollama_local",
                type="ollama",
                base_url="http://127.0.0.1:11434",
                is_local=True,
                allowed_sensitivities=[
                    DataSensitivity.PUBLICO,
                    DataSensitivity.INTERNO,
                    DataSensitivity.CONFIDENCIAL,
                ],
                max_concurrency=2,
                safety_reserve_pct=0.0,
                priority=4,
                weight=0.5,
                models=[
                    ModelConfig(
                        id="llama3.1",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            supports_tools=True,
                            supports_vision=False,
                            supports_structured_output=True,
                            tier=QualityTier.B,
                            cost_input_per_1m=0.0,
                            cost_output_per_1m=0.0,
                            pricing_verified=True,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="local",
                        period="day",
                        token_limit=None,
                        confidence=ConfidenceLevel.EXATO,
                        verified=True,
                    )
                ],
            ),
        ],
        scheduler=SchedulerConfig(
            strategy="aproveitar-cota",
            time_rotation=[
                TimeRotationSlot(provider="gemini", duration_minutes=60),
                TimeRotationSlot(provider="openai", duration_minutes=60),
                TimeRotationSlot(provider="anthropic", duration_minutes=60),
            ],
        ),
        agents=default_agents_config(),
        policies=PoliciesConfig(),
        dashboard=DashboardConfig(),
        budget=BudgetConfig(),
    )


def build_free_profile_config() -> OsquestreisConfig:
    """Perfil de exemplo: uso pessoal gratuito (3 provedores com camada gratuita via API + 1 modelo local).

    IMPORTANTE: limites, modelos e políticas de treino abaixo são PLACEHOLDERS (`verified=False`)
    a conferir na documentação oficial atual de cada provedor.
    """
    return OsquestreisConfig(
        workspace="workspace",
        state_dir=".osquestreis",
        max_parallel=3,
        max_review_rounds=2,
        providers=[
            ProviderConfig(
                name="gemini_free",
                type="gemini",
                api_key_env="GEMINI_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="desconhecido",
                allowed_sensitivities=[DataSensitivity.PUBLICO],
                max_concurrency=2,
                safety_reserve_pct=10.0,
                priority=1,
                models=[
                    ModelConfig(
                        id="gemini-2.5-flash",
                        capabilities=ModelCapabilities(
                            context_window=1_000_000,
                            tier=QualityTier.A,
                            camada="gratuita",
                            treina_com_seus_dados="desconhecido",
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="diaria",
                        period="day",
                        token_limit=250_000,
                        request_limit=500,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="groq_free",
                type="openai_compat",
                base_url="https://api.groq.com/openai/v1",
                api_key_env="GROQ_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="falso",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                max_concurrency=2,
                safety_reserve_pct=10.0,
                priority=2,
                models=[
                    ModelConfig(
                        id="llama-3.3-70b-versatile",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            camada="gratuita",
                            treina_com_seus_dados="falso",
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="diaria",
                        period="day",
                        token_limit=100_000,
                        request_limit=1000,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="openrouter_free",
                type="openai_compat",
                base_url="https://openrouter.ai/api/v1",
                api_key_env="OPENROUTER_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="desconhecido",
                allowed_sensitivities=[DataSensitivity.PUBLICO],
                max_concurrency=2,
                safety_reserve_pct=10.0,
                priority=3,
                models=[
                    ModelConfig(
                        id="meta-llama/llama-3.3-70b-instruct:free",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            camada="gratuita",
                            treina_com_seus_dados="desconhecido",
                            pricing_verified=False,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="diaria",
                        period="day",
                        token_limit=100_000,
                        request_limit=200,
                        confidence=ConfidenceLevel.MANUAL,
                        verified=False,
                    )
                ],
            ),
            ProviderConfig(
                name="ollama_local",
                type="ollama",
                base_url="http://127.0.0.1:11434",
                is_local=True,
                camada="local",
                treina_com_seus_dados="falso",
                allowed_sensitivities=[
                    DataSensitivity.PUBLICO,
                    DataSensitivity.INTERNO,
                    DataSensitivity.CONFIDENCIAL,
                ],
                max_concurrency=2,
                safety_reserve_pct=0.0,
                priority=4,
                models=[
                    ModelConfig(
                        id="llama3.1",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            camada="local",
                            treina_com_seus_dados="falso",
                            pricing_verified=True,
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(
                        name="local",
                        period="day",
                        token_limit=None,
                        confidence=ConfidenceLevel.EXATO,
                        verified=True,
                    )
                ],
            ),
        ],
        scheduler=SchedulerConfig(strategy="somente-gratuito"),
        free_mode=FreeModeConfig(
            enabled=True,
            fallback_chain=["gemini_free", "groq_free", "openrouter_free", "ollama_local"],
            on_exhausted="esperar-renovacao",
            use_local_fallback=True,
            paid_confirmed=False,
        ),
        agents=default_agents_config(),
        policies=PoliciesConfig(),
        dashboard=DashboardConfig(),
        budget=BudgetConfig(paid_budget_usd=0.0),
    )


def build_demo_config() -> OsquestreisConfig:
    """Configuração 100% offline com provedores falsos para demonstração sem chaves."""
    cfg = build_default_config()
    for p in cfg.providers:
        p.type = "fake"
        p.api_key_env = None
        if not p.is_local:
            p.camada = "gratuita"
            p.treina_com_seus_dados = "falso"
        else:
            p.camada = "local"
            p.treina_com_seus_dados = "falso"
    cfg.free_mode = FreeModeConfig(
        enabled=True,
        fallback_chain=[p.name for p in cfg.providers],
        on_exhausted="esperar-renovacao",
        use_local_fallback=True,
        paid_confirmed=False,
    )
    cfg.policies.approve_mode = "auto"
    return cfg
