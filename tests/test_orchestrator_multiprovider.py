"""Testes das Fases 4, 5 e 6: orquestrador multi-provedor, failover em tool loop, checkpoint/auto-resume e segurança."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from osquestreis.agent import Agent
from osquestreis.config import PoliciesConfig, QuotaWindowConfig, SchedulerConfig
from osquestreis.defaults import build_demo_config
from osquestreis.errors import ApprovalDeniedError, OsquestreisError
from osquestreis.memory import StateStore
from osquestreis.orchestrator import Orchestrator, Step
from osquestreis.providers.fake import FakeScriptStep, make_fake_provider
from osquestreis.quota import FakeClock, QuotaTracker
from osquestreis.scheduler import ProviderScheduler
from osquestreis.security import ApprovalGate, redact_obj, redact_text
from osquestreis.tools import builtin_tools, tool
from osquestreis.types import ToolUseBlock


@pytest.mark.asyncio
async def test_mid_tool_loop_failover_preserves_neutral_history():
    """Provedor 1 chama ferramenta, depois esgota cota; Provedor 2 recebe o histórico e conclui."""
    @tool("Soma dois números")
    def somar(a: int, b: int) -> int:
        return a + b

    p1 = make_fake_provider(
        "p1",
        priority=1,
        script=[
            FakeScriptStep(
                text="Vou somar",
                tool_calls=[ToolUseBlock(id="tc_1", name="somar", input={"a": 10, "b": 32})],
            ),
            FakeScriptStep(error="quota_exhausted"),
        ],
    )
    p2 = make_fake_provider(
        "p2",
        priority=2,
        script=[FakeScriptStep(text="A soma é 42.")],
    )

    tracker = QuotaTracker(":memory:", providers=[p1.config, p2.config])
    sched = ProviderScheduler(
        [p1, p2],
        tracker,
        config=SchedulerConfig(strategy="prioridade-com-fallback"),
    )
    ag = Agent("calc", "faz contas", "Você calcula.", tools=[somar])
    res = await ag.arun(sched, "Quanto é 10 + 32?")

    assert res.output == "A soma é 42."
    assert res.providers_used == ["p1", "p2"]
    # Garante que p2 recebeu o histórico completo com a chamada de ferramenta e o resultado '42'
    assert len(p2.calls) == 1
    p2_msgs = p2.calls[0].messages
    assert len(p2_msgs) == 3  # user, assistant(tool_use), tool(tool_result)
    assert "42" in p2_msgs[2].content[0].content
    tracker.close()


@pytest.mark.asyncio
async def test_all_quotas_exhausted_checkpoint_and_auto_resume(tmp_path):
    """Quando todas as cotas esgotam, salva checkpoint e retoma automaticamente após a renovação."""
    clock = FakeClock(datetime(2026, 11, 28, 14, 50, 0, tzinfo=timezone.utc))
    # Cota horária de 1500 tokens (útil 1350). Plano+s1 consomem 1100; s2 não cabe -> pausa até 15:00!
    p1 = make_fake_provider(
        "p1",
        quota_windows=[QuotaWindowConfig(name="horaria", period="hour", token_limit=1500)],
        script=[
            # 1) plano com 2 passos sequenciais
            FakeScriptStep(
                text=json.dumps(
                    [
                        {"id": "s1", "agente": "a", "tarefa": "passo 1", "depends_on": [], "estimativa_tokens": 200},
                        {"id": "s2", "agente": "a", "tarefa": "passo 2", "depends_on": ["s1"], "estimativa_tokens": 200},
                    ]
                ),
                input_tokens=50,
                output_tokens=50,
            ),
            # 2) passo s1 consome 1000 (total=1100, sobra 250 útil < ~530 necessários para s2)
            FakeScriptStep(text="resultado s1", input_tokens=600, output_tokens=400),
            # 3) após renovação da hora, passo s2 roda
            FakeScriptStep(text="resultado s2", input_tokens=100, output_tokens=100),
            # 4) consolidador
            FakeScriptStep(text="FINAL APÓS RETOMADA", input_tokens=100, output_tokens=50),
        ],
    )

    tracker = QuotaTracker(tmp_path / "q.db", providers=[p1.config], clock=clock)
    store = StateStore(tmp_path / "s.db", clock=clock)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.advance(seconds=seconds)

    sched = ProviderScheduler([p1], tracker, clock=clock, sleep_fn=fake_sleep)
    orq = Orchestrator(
        [Agent("a", "faz tudo", "sou a")],
        scheduler=sched,
        quota_tracker=tracker,
        state_store=store,
        clock=clock,
        sleep_fn=fake_sleep,
        verbose=False,
    )

    res = await orq.arun("objetivo longo", auto_resume=True)
    assert res["status"] == "completed"
    assert res["final"] == "FINAL APÓS RETOMADA"
    assert len(slept) == 1
    assert slept[0] >= 600.0  # aguardou os 10 minutos até 15:00
    saved = store.get_run(res["run_id"])
    assert saved is not None and saved["status"] == "completed"
    tracker.close()
    store.close()


@pytest.mark.asyncio
async def test_cross_provider_review_and_demo_config(tmp_path):
    cfg = build_demo_config()
    cfg.workspace = str(tmp_path / "ws")
    cfg.state_dir = str(tmp_path / ".osquestreis")
    orq = Orchestrator.from_model_config(cfg, verbose=False)

    # Dry-run primeiro
    dry = await orq.arun("Criar script", dry_run=True)
    assert dry["dry_run"] is True
    assert "simulacao" in dry

    # Execução real offline com provedores falsos
    res = await orq.arun("Criar script")
    assert res["status"] == "completed"
    assert len(res["resultados"]) == 3
    assert os.path.exists(res["arquivo_log"])
    if orq.quota_tracker:
        orq.quota_tracker.close()
    orq.state_store.close()


def test_dag_cycle_rejected_in_validation():
    orq = Orchestrator([Agent("a", "d", "s")], verbose=False)
    with pytest.raises(OsquestreisError, match="circular"):
        orq._validar(
            [
                Step("s1", "a", "t1", ["s2"]),
                Step("s2", "a", "t2", ["s1"]),
            ]
        )


def test_security_redaction_approval_gate_and_sandbox(tmp_path):
    raw = "Erro usando chave sk-ant-api03-SECRETVALUE1234567890 e Bearer tok_abcdefghijklmno"
    red = redact_text(raw)
    assert "SECRETVALUE" not in red
    assert "tok_abcdefghijklmno" not in red
    assert "[REDIGIDO]" in red

    obj = redact_obj({"api_key": "minha-chave-secreta", "ok": "texto normal"})
    assert obj["api_key"] == "[REDIGIDO]"
    assert obj["ok"] == "texto normal"

    gate_deny = ApprovalGate(PoliciesConfig(approve_mode="confirmar-acoes-perigosas"), callback=lambda n, a: False)
    with pytest.raises(ApprovalDeniedError):
        gate_deny.check("run_python", {"code": "print(1)"})
    # ferramenta não perigosa passa sem pedir aprovação
    gate_deny.check("list_files", {})

    # Sandbox não vaza variável ANTHROPIC_API_KEY para subprocesso Python
    ferr = builtin_tools(tmp_path / "ws")
    out = ferr["run_python"](code="import os; print('KEY' in ''.join(os.environ.keys()))")
    assert "False" in out
