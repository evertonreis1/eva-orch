"""Calibração empírica de qualidade por tarefa, detecção de degradação (drift) e testes canário em sombra."""
from __future__ import annotations

import sqlite3
import threading
from datetime import timezone
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, List, Optional

from pydantic import BaseModel

from .quota.clock import Clock, SystemClock

if TYPE_CHECKING:
    from .events import EventBus


class ModelCalibrationStats(BaseModel):
    provider: str
    model: str
    agent: str
    samples: int
    first_pass_rate: float
    avg_review_score: float
    rework_multiplier: float
    effective_cost_per_approved: float
    empirical_score: float  # 0.0 a 1.0 (suavização bayesiana)
    drift_detected: bool = False
    drift_detail: Optional[str] = None


class CanaryRecommendation(BaseModel):
    agent: str
    primary_provider: str
    primary_model: str
    candidate_provider: str
    candidate_model: str
    samples: int
    primary_avg_score: float
    candidate_avg_score: float
    quality_retention_pct: float
    estimated_savings_pct: float
    verdict: str  # PROMOVER | MANTER_PRIMARIO | COLETAR_MAIS_DADOS
    reason: str


class CalibrationEngine:
    """Rastreia qualidade real (aprovação em 1ª passada, retrabalho, drift) e recomenda promoções via canário."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        clock: Optional[Clock] = None,
        event_bus: Optional[EventBus] = None,
    ) -> None:
        self.db_path = str(db_path)
        self.clock: Clock = clock or SystemClock()
        self.event_bus = event_bus
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calibration_obs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    approved_first_pass INTEGER NOT NULL,
                    review_score REAL NOT NULL,
                    first_attempt_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cal_lookup ON calibration_obs(provider, model, agent, ts);

                CREATE TABLE IF NOT EXISTS canary_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    agent TEXT NOT NULL,
                    primary_provider TEXT NOT NULL,
                    primary_model TEXT NOT NULL,
                    candidate_provider TEXT NOT NULL,
                    candidate_model TEXT NOT NULL,
                    primary_score REAL NOT NULL,
                    candidate_score REAL NOT NULL,
                    primary_cost_usd REAL NOT NULL,
                    candidate_cost_usd REAL NOT NULL,
                    notes TEXT
                );
                """
            )
            self._conn.commit()

    def record_outcome(
        self,
        provider: str,
        model: str,
        agent: str,
        *,
        approved_first_pass: bool,
        review_score: float = 8.0,
        first_attempt_tokens: int = 500,
        total_tokens: int = 500,
        cost_usd: float = 0.0,
    ) -> Optional[str]:
        """Registra resultado real de uma etapa e verifica se houve degradação silenciosa (drift)."""
        now_ts = self.clock.now().astimezone(timezone.utc).timestamp()
        clamped_score = max(0.0, min(10.0, float(review_score)))
        first_toks = max(1, int(first_attempt_tokens))
        tot_toks = max(first_toks, int(total_tokens))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO calibration_obs
                (ts, provider, model, agent, approved_first_pass, review_score, first_attempt_tokens, total_tokens, cost_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_ts,
                    provider,
                    model,
                    agent,
                    1 if approved_first_pass else 0,
                    clamped_score,
                    first_toks,
                    tot_toks,
                    float(cost_usd),
                ),
            )
            self._conn.commit()
            drift_msg = self.detect_drift(provider, model, agent)
        if drift_msg and self.event_bus:
            self.event_bus.emit(
                "model_drift_detected",
                provider=provider,
                model=model,
                agent=agent,
                detail=drift_msg,
            )
        return drift_msg

    def detect_drift(
        self,
        provider: str,
        model: str,
        agent: str,
        *,
        recent_n: int = 3,
        min_baseline: int = 3,
    ) -> Optional[str]:
        """Compara as últimas N execuções contra a linha de base histórica para detectar queda silenciosa."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT approved_first_pass, review_score
                FROM calibration_obs
                WHERE provider = ? AND model = ? AND agent = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (provider, model, agent, recent_n + 20),
            ).fetchall()
        if len(rows) < recent_n + min_baseline:
            return None
        recent = rows[:recent_n]
        baseline = rows[recent_n:]
        rec_score = sum(float(r["review_score"]) for r in recent) / len(recent)
        base_score = sum(float(r["review_score"]) for r in baseline) / len(baseline)
        rec_pass = sum(int(r["approved_first_pass"]) for r in recent) / len(recent)
        base_pass = sum(int(r["approved_first_pass"]) for r in baseline) / len(baseline)

        if (base_score - rec_score) >= 1.5 or (base_pass - rec_pass) >= 0.30:
            return (
                f"Degradação detectada em {provider}/{model} ({agent}): "
                f"nota caiu de {base_score:.1f} para {rec_score:.1f} e aprovação em 1ª passada "
                f"de {base_pass * 100:.0f}% para {rec_pass * 100:.0f}%."
            )
        return None

    def empirical_score(self, provider: str, model: str, agent: Optional[str] = None) -> float:
        """Retorna pontuação empírica suavizada (0.0 a 1.0) penalizando retrabalho e reprovações."""
        prior_mean = 0.65
        prior_weight = 2.0
        with self._lock:
            if agent:
                rows = self._conn.execute(
                    """
                    SELECT approved_first_pass, review_score, first_attempt_tokens, total_tokens
                    FROM calibration_obs
                    WHERE provider = ? AND model = ? AND agent = ?
                    ORDER BY id DESC LIMIT 30
                    """,
                    (provider, model, agent),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT approved_first_pass, review_score, first_attempt_tokens, total_tokens
                    FROM calibration_obs
                    WHERE provider = ? AND model = ?
                    ORDER BY id DESC LIMIT 30
                    """,
                    (provider, model),
                ).fetchall()
        if not rows:
            return prior_mean

        obs_scores: List[float] = []
        for r in rows:
            norm_review = float(r["review_score"]) / 10.0
            first_pass = float(r["approved_first_pass"])
            rework_ratio = float(r["total_tokens"]) / max(1.0, float(r["first_attempt_tokens"]))
            rework_efficiency = min(1.0, 1.0 / max(1.0, rework_ratio))
            obs_scores.append(0.50 * norm_review + 0.30 * first_pass + 0.20 * rework_efficiency)

        n = len(obs_scores)
        smoothed = (prior_mean * prior_weight + sum(obs_scores)) / (prior_weight + n)
        return round(max(0.0, min(1.0, smoothed)), 4)

    def leaderboard(self) -> List[ModelCalibrationStats]:
        with self._lock:
            groups = self._conn.execute(
                """
                SELECT
                    provider, model, agent,
                    COUNT(*) AS n,
                    AVG(approved_first_pass) AS pass_rate,
                    AVG(review_score) AS avg_score,
                    AVG(CAST(total_tokens AS REAL) / MAX(1, first_attempt_tokens)) AS rework_mult,
                    SUM(cost_usd) AS sum_cost,
                    SUM(approved_first_pass) AS sum_approved
                FROM calibration_obs
                GROUP BY provider, model, agent
                """
            ).fetchall()

        out: List[ModelCalibrationStats] = []
        for g in groups:
            prov, mod, ag = str(g["provider"]), str(g["model"]), str(g["agent"])
            drift = self.detect_drift(prov, mod, ag)
            approved_cnt = max(1, int(g["sum_approved"] or 0))
            eff_cost = float(g["sum_cost"] or 0.0) / approved_cnt
            out.append(
                ModelCalibrationStats(
                    provider=prov,
                    model=mod,
                    agent=ag,
                    samples=int(g["n"]),
                    first_pass_rate=round(float(g["pass_rate"]), 3),
                    avg_review_score=round(float(g["avg_score"]), 2),
                    rework_multiplier=round(float(g["rework_mult"]), 2),
                    effective_cost_per_approved=round(eff_cost, 6),
                    empirical_score=self.empirical_score(prov, mod, ag),
                    drift_detected=drift is not None,
                    drift_detail=drift,
                )
            )
        out.sort(key=lambda x: x.empirical_score, reverse=True)
        return out

    # ---------- Shadow Canary Testing ----------
    def record_canary(
        self,
        *,
        agent: str,
        primary_provider: str,
        primary_model: str,
        candidate_provider: str,
        candidate_model: str,
        primary_score: float,
        candidate_score: float,
        primary_cost_usd: float,
        candidate_cost_usd: float,
        notes: str = "",
    ) -> None:
        now_ts = self.clock.now().astimezone(timezone.utc).timestamp()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO canary_runs
                (ts, agent, primary_provider, primary_model, candidate_provider, candidate_model,
                 primary_score, candidate_score, primary_cost_usd, candidate_cost_usd, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_ts,
                    agent,
                    primary_provider,
                    primary_model,
                    candidate_provider,
                    candidate_model,
                    float(primary_score),
                    float(candidate_score),
                    float(primary_cost_usd),
                    float(candidate_cost_usd),
                    notes,
                ),
            )
            self._conn.commit()
        if self.event_bus:
            self.event_bus.emit(
                "canary_evaluated",
                agent=agent,
                primary=f"{primary_provider}/{primary_model}",
                candidate=f"{candidate_provider}/{candidate_model}",
                primary_score=primary_score,
                candidate_score=candidate_score,
            )

    async def run_shadow_canary(
        self,
        *,
        agent: str,
        primary_provider: str,
        primary_model: str,
        primary_output: str,
        primary_cost_usd: float,
        candidate_provider: str,
        candidate_model: str,
        run_candidate_fn: Callable[[], Awaitable[tuple[str, float]]],
        score_fn: Callable[[str], Awaitable[float]],
    ) -> CanaryRecommendation:
        """Executa o modelo candidato em sombra, avalia ambos pela mesma rubrica e gera recomendação."""
        cand_output, cand_cost = await run_candidate_fn()
        prim_score = await score_fn(primary_output)
        cand_score = await score_fn(cand_output)
        self.record_canary(
            agent=agent,
            primary_provider=primary_provider,
            primary_model=primary_model,
            candidate_provider=candidate_provider,
            candidate_model=candidate_model,
            primary_score=prim_score,
            candidate_score=cand_score,
            primary_cost_usd=primary_cost_usd,
            candidate_cost_usd=cand_cost,
        )
        recs = [
            r
            for r in self.get_recommendations(min_samples=1)
            if r.agent == agent
            and r.primary_provider == primary_provider
            and r.candidate_provider == candidate_provider
        ]
        return recs[0]

    def get_recommendations(self, *, min_samples: int = 2) -> List[CanaryRecommendation]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    agent, primary_provider, primary_model, candidate_provider, candidate_model,
                    COUNT(*) AS n,
                    AVG(primary_score) AS p_score,
                    AVG(candidate_score) AS c_score,
                    AVG(primary_cost_usd) AS p_cost,
                    AVG(candidate_cost_usd) AS c_cost
                FROM canary_runs
                GROUP BY agent, primary_provider, primary_model, candidate_provider, candidate_model
                """
            ).fetchall()

        recs: List[CanaryRecommendation] = []
        for r in rows:
            n = int(r["n"])
            p_score = float(r["p_score"])
            c_score = float(r["c_score"])
            p_cost = float(r["p_cost"])
            c_cost = float(r["c_cost"])
            retention = round((c_score / max(0.1, p_score)) * 100.0, 1)
            savings = round(((p_cost - c_cost) / p_cost) * 100.0, 1) if p_cost > 0 else (100.0 if c_cost == 0 else 0.0)

            if n < min_samples:
                verdict = "COLETAR_MAIS_DADOS"
                reason = f"Apenas {n}/{min_samples} canários executados; retenção parcial {retention}%."
            elif retention >= 92.0 and c_score >= 7.5 and c_cost <= p_cost:
                verdict = "PROMOVER"
                reason = (
                    f"{r['candidate_provider']}/{r['candidate_model']} manteve {retention}% da qualidade "
                    f"({c_score:.1f} vs {p_score:.1f}) com {savings:.1f}% de economia em {n} canários."
                )
            else:
                verdict = "MANTER_PRIMARIO"
                reason = (
                    f"{r['candidate_provider']}/{r['candidate_model']} ficou abaixo do corte "
                    f"({c_score:.1f} vs {p_score:.1f}; retenção {retention}%)."
                )
            recs.append(
                CanaryRecommendation(
                    agent=str(r["agent"]),
                    primary_provider=str(r["primary_provider"]),
                    primary_model=str(r["primary_model"]),
                    candidate_provider=str(r["candidate_provider"]),
                    candidate_model=str(r["candidate_model"]),
                    samples=n,
                    primary_avg_score=round(p_score, 2),
                    candidate_avg_score=round(c_score, 2),
                    quality_retention_pct=retention,
                    estimated_savings_pct=savings,
                    verdict=verdict,
                    reason=reason,
                )
            )
        return recs
