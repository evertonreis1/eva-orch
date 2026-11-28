"""Descoberta automática zero-config de chaves de API no ambiente e modelos locais no Ollama."""
from __future__ import annotations

import os
from typing import List, Optional, Tuple

import httpx

from .config import (
    BudgetConfig,
    DashboardConfig,
    EvaOrchConfig,
    FreeModeConfig,
    ModelConfig,
    PoliciesConfig,
    ProviderConfig,
    QuotaWindowConfig,
    SchedulerConfig,
)
from .defaults import build_demo_config, default_agents_config
from .types import ConfidenceLevel, DataSensitivity, ModelCapabilities, QualityTier


def probe_ollama_models(
    base_url: str = "http://127.0.0.1:11434",
    *,
    timeout: float = 0.8,
    http_client: Optional[httpx.Client] = None,
) -> List[str]:
    """Detecta modelos instalados no Ollama local; retorna lista vazia se offline."""
    url = f"{base_url.rstrip('/')}/api/tags"
    try:
        if http_client is not None:
            resp = http_client.get(url, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                resp = client.get(url)
        if resp.status_code != 200:
            return []
        data = resp.json()
        models = data.get("models") or []
        return [str(m["name"]) for m in models if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def auto_discover_config(
    *,
    probe_ollama: bool = True,
    ollama_url: str = "http://127.0.0.1:11434",
    allow_paid: bool = False,
    fallback_demo: bool = True,
    http_client: Optional[httpx.Client] = None,
) -> Tuple[EvaOrchConfig, List[str]]:
    """Monta automaticamente um EvaOrchConfig a partir das variáveis de ambiente e Ollama local."""
    providers: List[ProviderConfig] = []
    notes: List[str] = []

    if os.environ.get("GEMINI_API_KEY"):
        providers.append(
            ProviderConfig(
                name="gemini_free",
                type="gemini",
                api_key_env="GEMINI_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="desconhecido",
                allowed_sensitivities=[DataSensitivity.PUBLICO],
                priority=1,
                models=[
                    ModelConfig(
                        id="gemini-3.8-flash",
                        capabilities=ModelCapabilities(
                            context_window=1_000_000,
                            tier=QualityTier.A,
                            camada="gratuita",
                            treina_com_seus_dados="desconhecido",
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(name="diaria", period="day", token_limit=250_000, confidence=ConfidenceLevel.MANUAL)
                ],
            )
        )
        notes.append("Detectado GEMINI_API_KEY -> gemini_free (gemini-3.8-flash)")

    if os.environ.get("GROQ_API_KEY"):
        providers.append(
            ProviderConfig(
                name="groq_free",
                type="openai_compat",
                base_url="https://api.groq.com/openai/v1",
                api_key_env="GROQ_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="falso",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                priority=2,
                models=[
                    ModelConfig(
                        id="llama-3.3-70b-versatile",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            camada="gratuita",
                            treina_com_seus_dados="falso",
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(name="diaria", period="day", token_limit=100_000, confidence=ConfidenceLevel.MANUAL)
                ],
            )
        )
        notes.append("Detectado GROQ_API_KEY -> groq_free (llama-3.3-70b-versatile)")

    if os.environ.get("OPENROUTER_API_KEY"):
        providers.append(
            ProviderConfig(
                name="openrouter_free",
                type="openai_compat",
                base_url="https://openrouter.ai/api/v1",
                api_key_env="OPENROUTER_API_KEY",
                camada="gratuita",
                treina_com_seus_dados="desconhecido",
                allowed_sensitivities=[DataSensitivity.PUBLICO],
                priority=3,
                models=[
                    ModelConfig(
                        id="meta-llama/llama-3.3-70b-instruct:free",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            camada="gratuita",
                            treina_com_seus_dados="desconhecido",
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(name="diaria", period="day", token_limit=100_000, confidence=ConfidenceLevel.MANUAL)
                ],
            )
        )
        notes.append("Detectado OPENROUTER_API_KEY -> openrouter_free")

    if os.environ.get("ANTHROPIC_API_KEY"):
        providers.append(
            ProviderConfig(
                name="anthropic",
                type="anthropic",
                api_key_env="ANTHROPIC_API_KEY",
                camada="paga",
                treina_com_seus_dados="falso",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                priority=4,
                models=[
                    ModelConfig(
                        id="claude-sonnet-4-20250514",
                        capabilities=ModelCapabilities(
                            context_window=200_000,
                            tier=QualityTier.A,
                            cost_input_per_1m=3.0,
                            cost_output_per_1m=15.0,
                            camada="paga",
                            treina_com_seus_dados="falso",
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(name="diaria", period="day", token_limit=500_000, confidence=ConfidenceLevel.MANUAL)
                ],
            )
        )
        notes.append("Detectado ANTHROPIC_API_KEY -> anthropic (camada paga)")

    if os.environ.get("OPENAI_API_KEY"):
        providers.append(
            ProviderConfig(
                name="openai",
                type="openai",
                api_key_env="OPENAI_API_KEY",
                camada="paga",
                treina_com_seus_dados="falso",
                allowed_sensitivities=[DataSensitivity.PUBLICO, DataSensitivity.INTERNO],
                priority=5,
                models=[
                    ModelConfig(
                        id="gpt-4.1-mini",
                        capabilities=ModelCapabilities(
                            context_window=128_000,
                            tier=QualityTier.B,
                            cost_input_per_1m=0.4,
                            cost_output_per_1m=1.6,
                            camada="paga",
                            treina_com_seus_dados="falso",
                        ),
                    )
                ],
                quota_windows=[
                    QuotaWindowConfig(name="horaria", period="hour", token_limit=200_000, confidence=ConfidenceLevel.MANUAL)
                ],
            )
        )
        notes.append("Detectado OPENAI_API_KEY -> openai (camada paga)")

    if probe_ollama:
        ollama_models = probe_ollama_models(ollama_url, http_client=http_client)
        if ollama_models:
            providers.append(
                ProviderConfig(
                    name="ollama_local",
                    type="ollama",
                    base_url=ollama_url,
                    is_local=True,
                    camada="local",
                    treina_com_seus_dados="falso",
                    allowed_sensitivities=[
                        DataSensitivity.PUBLICO,
                        DataSensitivity.INTERNO,
                        DataSensitivity.CONFIDENCIAL,
                    ],
                    priority=10,
                    safety_reserve_pct=0.0,
                    models=[
                        ModelConfig(
                            id=mid,
                            capabilities=ModelCapabilities(
                                context_window=128_000,
                                tier=QualityTier.B,
                                camada="local",
                                treina_com_seus_dados="falso",
                                pricing_verified=True,
                            ),
                        )
                        for mid in ollama_models[:5]
                    ],
                    quota_windows=[
                        QuotaWindowConfig(name="local", period="day", token_limit=None, confidence=ConfidenceLevel.EXATO, verified=True)
                    ],
                )
            )
            notes.append(f"Detectado Ollama local em {ollama_url} -> modelos: {', '.join(ollama_models[:5])}")

    if not providers:
        if fallback_demo:
            notes.append("Nenhuma chave de API ou Ollama local detectado -> usando modo DEMO offline")
            return build_demo_config(), notes
        raise ValueError("Nenhum provedor detectado nas variaveis de ambiente ou no Ollama local.")

    has_free_or_local = any(p.camada in ("gratuita", "local") for p in providers)
    has_paid = any(p.camada == "paga" for p in providers)
    paid_allowed = allow_paid or (has_paid and not has_free_or_local)
    free_chain = [p.name for p in providers if p.camada == "gratuita"] + [p.name for p in providers if p.camada == "local"]

    cfg = EvaOrchConfig(
        providers=providers,
        scheduler=SchedulerConfig(
            strategy="gratuito-depois-pago" if (has_free_or_local and paid_allowed) else ("somente-gratuito" if has_free_or_local else "aproveitar-cota")
        ),
        free_mode=FreeModeConfig(
            enabled=has_free_or_local,
            fallback_chain=free_chain,
            on_exhausted="esperar-renovacao",
            use_local_fallback=True,
            paid_confirmed=paid_allowed,
        ),
        agents=default_agents_config(),
        policies=PoliciesConfig(),
        dashboard=DashboardConfig(),
        budget=BudgetConfig(paid_budget_usd=10.0 if paid_allowed else 0.0),
    )
    return cfg, notes
