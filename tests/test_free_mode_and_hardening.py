"""Testes obrigatórios do Modo Gratuito, conformidade, privacidade de treino, reserva atômica, crash/resume e doctor."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from osquestreis.agent import Agent
from osquestreis.cli import main
from osquestreis.config import (
    FreeModeConfig,
    OsquestreisConfig,
    ProviderConfig,
    QuotaWindowConfig,
    SchedulerConfig,
)
from osquestreis.dashboard import create_dashboard_app
from osquestreis.defaults import build_demo_config, build_free_profile_config
from osquestreis.errors import NoAvailableProviderError
from osquestreis.memory import StateStore
from osquestreis.orchestrator import Orchestrator
from osquestreis.providers.fake import FakeScriptStep, make_fake_provider
from osquestreis.quota import QuotaTracker
from osquestreis.scheduler import ProviderScheduler
from osquestreis.types import (
    CompletionRequest,
    DataSensitivity,
    Message,
    Role,
    TaskRequirements,
)


def test_duplicate_provider_keys_refused_unless_opt_in():
    with pytest.raises(ValueError, match="permite_varias_chaves=false"):
        OsquestreisConfig(
            providers=[
                ProviderConfig(name="anth_1", type="anthropic", api_key_env="KEY_1"),
                ProviderConfig(name="anth_2", type="anthropic", api_key_env="KEY_2"),
            ]
        )

    # Com opt-in explícito em ambas, é aceito
    cfg_ok = OsquestreisConfig(
        providers=[
            ProviderConfig(name="anth_1", type="anthropic", api_key_env="KEY_1", permite_varias_chaves=True),
            ProviderConfig(name="anth_2", type="anthropic", api_key_env="KEY_2", permite_varias_chaves=True),
        ]
    )
    assert len(cfg_ok.providers) == 2


@pytest.mark.asyncio
async def test_free_chain_order_and_never_falls_into_paid_without_confirmation():
    g1 = make_fake_provider(
        "g1",
        camada="gratuita",
        script=[FakeScriptStep(error="quota_exhausted")],
    )
    g2 = make_fake_provider(
        "g2",
        camada="gratuita",
        script=[FakeScriptStep(text="ok g2"), FakeScriptStep(error="quota_exhausted")],
    )
    loc = make_fake_provider(
        "local",
        is_local=True,
        camada="local",
        script=[FakeScriptStep(text="ok local"), FakeScriptStep(error="quota_exhausted")],
    )
    paid = make_fake_provider(
        "pago",
        camada="paga",
        script=[FakeScriptStep(text="ok pago")],
    )

    tracker = QuotaTracker(":memory:", providers=[g1.config, g2.config, loc.config, paid.config])
    free_cfg = FreeModeConfig(
        enabled=True,
        fallback_chain=["g1", "g2", "local"],
        use_local_fallback=True,
        paid_confirmed=False,
    )
    sched = ProviderScheduler(
        [g1, g2, loc, paid],
        tracker,
        config=SchedulerConfig(strategy="gratuito-depois-pago"),
        free_mode=free_cfg,
        paid_budget_usd=0.0,
    )

    req_fn = lambda m: CompletionRequest(model=m, messages=[Message.text(Role.USER, "oi")])  # noqa: E731

    # 1ª chamada: g1 esgota -> cai em g2
    r1, d1 = await sched.execute_with_failover(req_fn, TaskRequirements())
    assert r1.text() == "ok g2"
    assert d1.chosen_provider == "g2"

    # 2ª chamada: g2 esgota -> cai em local
    r2, d2 = await sched.execute_with_failover(req_fn, TaskRequirements())
    assert r2.text() == "ok local"
    assert d2.chosen_provider == "local"

    # 3ª chamada: local esgota -> NUNCA cai em pago sem confirmação!
    with pytest.raises(NoAvailableProviderError):
        await sched.execute_with_failover(req_fn, TaskRequirements())
    assert len(paid.calls) == 0

    # Somente após confirmação explícita + orçamento > 0 pode usar pago
    sched.free_mode.paid_confirmed = True
    sched.paid_budget_usd = 5.0
    r3, d3 = await sched.execute_with_failover(req_fn, TaskRequirements())
    assert r3.text() == "ok pago"
    assert d3.chosen_provider == "pago"
    tracker.close()


def test_privacy_blocks_training_or_unknown_providers_for_internal_and_confidential():
    p_trains = make_fake_provider("free_trains", camada="gratuita", treina_com_seus_dados="verdadeiro")
    p_unknown = make_fake_provider("free_unknown", camada="gratuita", treina_com_seus_dados="desconhecido")
    p_private = make_fake_provider("free_private", camada="gratuita", treina_com_seus_dados="falso")
    p_local = make_fake_provider("ollama", is_local=True, camada="local", treina_com_seus_dados="falso")

    tracker = QuotaTracker(":memory:", providers=[p_trains.config, p_unknown.config, p_private.config, p_local.config])
    sched = ProviderScheduler([p_trains, p_unknown, p_private, p_local], tracker)

    # INTERNO bloqueia 'verdadeiro' e 'desconhecido', permite 'falso' e 'local'
    dec_int = sched.select(TaskRequirements(data_sensitivity=DataSensitivity.INTERNO))
    eligible_int = {c.provider for c in dec_int.candidates if c.eligible}
    assert eligible_int == {"free_private", "ollama"}

    # CONFIDENCIAL permite apenas local
    dec_conf = sched.select(TaskRequirements(data_sensitivity=DataSensitivity.CONFIDENCIAL))
    assert dec_conf.chosen_provider == "ollama"
    tracker.close()


@pytest.mark.asyncio
async def test_atomic_reservation_respects_safety_reserve_under_concurrency():
    # Limite 1000, reserva 10% -> útil = 900. Duas chamadas simultâneas pedindo 600 cada:
    # apenas UMA deve conseguir reservar em p1; a segunda deve falhar/ir para fallback sem gasto duplo!
    p1 = make_fake_provider(
        "p1",
        camada="gratuita",
        quota_windows=[QuotaWindowConfig(name="h", period="hour", token_limit=1000)],
        script=[
            FakeScriptStep(text="r1", sleep_seconds=0.05, input_tokens=300, output_tokens=300),
            FakeScriptStep(text="r2", sleep_seconds=0.05, input_tokens=300, output_tokens=300),
        ],
    )
    tracker = QuotaTracker(":memory:", providers=[p1.config])
    sched = ProviderScheduler([p1], tracker)

    async def _call():
        return await sched.execute_with_failover(
            lambda m: CompletionRequest(model=m, messages=[Message.text(Role.USER, "x")]),
            TaskRequirements(estimated_tokens=600),
        )

    results = await asyncio.gather(_call(), _call(), return_exceptions=True)
    ok_count = sum(1 for r in results if not isinstance(r, Exception))
    err_count = sum(1 for r in results if isinstance(r, NoAvailableProviderError))
    assert ok_count == 1
    assert err_count == 1
    assert tracker.get_provider_windows("p1")[0].used_tokens == 600
    tracker.close()


@pytest.mark.asyncio
async def test_crash_recovery_resumes_from_disk_checkpoint_without_rerunning_done_step(tmp_path):
    """Simula kill -9 após o passo s1 concluir: nova instância do Orchestrator retoma a partir de s2."""
    db_state = tmp_path / "state.db"
    db_quota = tmp_path / "quota.db"

    # Processo 1: planeja s1 -> s2, conclui s1 e salva checkpoint, mas "morre" (esgota cota) antes de s2
    p_before = make_fake_provider(
        "p1",
        camada="gratuita",
        script=[
            FakeScriptStep(
                text=json.dumps(
                    [
                        {"id": "s1", "agente": "a", "tarefa": "etapa 1", "depends_on": []},
                        {"id": "s2", "agente": "a", "tarefa": "etapa 2", "depends_on": ["s1"]},
                    ]
                )
            ),
            FakeScriptStep(text="SAIDA_S1_UNICA"),
            FakeScriptStep(error="quota_exhausted"),
        ],
    )
    t1 = QuotaTracker(db_quota, providers=[p_before.config])
    s1 = StateStore(db_state)
    orq1 = Orchestrator(
        [Agent("a", "d", "s")],
        scheduler=ProviderScheduler([p_before], t1),
        quota_tracker=t1,
        state_store=s1,
        verbose=False,
    )
    paused = await orq1.arun("objetivo resiliente")
    assert paused["status"] == "paused_quota"
    run_id = paused["run_id"]
    t1.close()
    s1.close()

    # Processo 2 (nova instância do zero lendo apenas o SQLite em disco): retoma e executa só s2 + consolidador!
    p_after = make_fake_provider(
        "p1",
        camada="gratuita",
        script=[
            FakeScriptStep(text="SAIDA_S2"),
            FakeScriptStep(text="FINAL_RESUMIDO"),
        ],
    )
    t2 = QuotaTracker(db_quota, providers=[p_after.config])
    s2 = StateStore(db_state)
    orq2 = Orchestrator(
        [Agent("a", "d", "s")],
        scheduler=ProviderScheduler([p_after], t2),
        quota_tracker=t2,
        state_store=s2,
        verbose=False,
    )
    resumed = await orq2.aresume(run_id)
    assert resumed["status"] == "completed"
    assert resumed["resultados"]["s1"] == "SAIDA_S1_UNICA"
    assert resumed["resultados"]["s2"] == "SAIDA_S2"
    assert len(p_after.calls) == 2  # apenas s2 + consolidador (não reexecutou s1!)
    t2.close()
    s2.close()


def test_dashboard_host_header_free_tab_and_cli_doctor_free_profile(tmp_path, monkeypatch, capsys):
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".osquestreis")
    orq = Orchestrator.from_model_config(cfg, verbose=False)
    app = create_dashboard_app(orq, token="tok123")
    client = TestClient(app)
    try:
        # Host inválido bloqueado (403)
        bad = client.get("/api/health", headers={"Host": "evil.example.com"})
        assert bad.status_code == 403

        # Overview contém free_quota, camada e treina_com_seus_dados
        ov = client.get("/api/overview", headers={"Authorization": "Bearer tok123"}).json()
        assert "free_quota" in ov
        assert ov["providers"][0]["camada"] in ("gratuita", "local", "paga")
        assert "treina_com_seus_dados" in ov["providers"][0]

        html = client.get("/").text
        assert "Camada Gratuita" in html
        assert "DADOS DESATUALIZADOS" in html
    finally:
        if orq.quota_tracker:
            orq.quota_tracker.close()
        orq.state_store.close()

    # Perfil pessoal gratuito válido
    free_prof = build_free_profile_config()
    assert free_prof.free_mode.enabled is True
    assert free_prof.budget.paid_budget_usd == 0.0

    # CLI: init --free, doctor --demo, run --free-only --demo
    monkeypatch.chdir(tmp_path)
    assert main(["init", "--free", "--force"]) == 0
    assert main(["doctor", "--demo"]) == 0
    assert "osquestreis doctor" in capsys.readouterr().out
    assert main(["run", "Teste gratuito", "--demo", "--free-only", "--quiet"]) == 0
