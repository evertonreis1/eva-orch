"""Agendador de provedores: filtro duro, pontuação, 7 estratégias, failover e modo sombra."""
from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple

from ..config import FreeModeConfig, SchedulerConfig

if TYPE_CHECKING:
    from ..calibration import CalibrationEngine
from ..errors import (
    AuthError,
    ContentBlockedError,
    InvalidRequestError,
    NoAvailableProviderError,
    OverloadedError,
    ProviderError,
    ProviderTimeoutError,
    QualityDegradationError,
    QuotaExhaustedError,
    RateLimitedError,
)
from ..providers.base import ProviderAdapter
from ..quota.clock import Clock, SystemClock
from ..quota.tracker import QuotaTracker
from ..types import (
    CandidateScore,
    CompletionRequest,
    CompletionResponse,
    ContentBlock,
    DataSensitivity,
    ModelCapabilities,
    RoutingDecision,
    StreamChunk,
    TaskRequirements,
    TextBlock,
    TokenUsage,
)
from .circuit_breaker import CircuitBreaker, CircuitState

StrategyFn = Callable[
    [List[Tuple[ProviderAdapter, str, ModelCapabilities]], TaskRequirements, "ProviderScheduler"],
    List[CandidateScore],
]
_CUSTOM_STRATEGIES: Dict[str, StrategyFn] = {}


def register_strategy(name: str, fn: StrategyFn) -> None:
    """Registra uma estratégia de agendamento customizada (plugin)."""
    _CUSTOM_STRATEGIES[name] = fn


class ProviderScheduler:
    """Escolhe dinamicamente o melhor provedor/modelo e executa com failover transparente."""

    def __init__(
        self,
        providers: List[ProviderAdapter],
        quota_tracker: QuotaTracker,
        config: Optional[SchedulerConfig] = None,
        clock: Optional[Clock] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        on_decision: Optional[Callable[[RoutingDecision], None]] = None,
        on_timeline: Optional[Callable[[Dict[str, Any]], None]] = None,
        free_mode: Optional[FreeModeConfig] = None,
        paid_budget_usd: Optional[float] = None,
        calibration_engine: Optional["CalibrationEngine"] = None,
    ) -> None:
        self.providers: Dict[str, ProviderAdapter] = {p.name: p for p in providers}
        self.quota_tracker = quota_tracker
        self.config = config or SchedulerConfig()
        self.free_mode = free_mode or FreeModeConfig()
        self.paid_budget_usd = paid_budget_usd
        self.calibration_engine = calibration_engine
        self.clock: Clock = clock or quota_tracker.clock or SystemClock()
        self._sleep = sleep_fn or asyncio.sleep
        self.on_decision = on_decision
        self.on_timeline = on_timeline

        self._breakers: Dict[str, CircuitBreaker] = {
            p.name: CircuitBreaker(
                failure_threshold=self.config.circuit_breaker_failures,
                recovery_seconds=self.config.circuit_breaker_recovery_seconds,
                clock=self.clock,
            )
            for p in providers
        }
        self._semaphores: Dict[str, asyncio.Semaphore] = {
            p.name: asyncio.Semaphore(max(1, p.config.max_concurrency)) for p in providers
        }
        self._paused: set[str] = set()
        self._forced_provider: Optional[str] = None
        self._cooldown_until: Dict[str, datetime] = {}
        self._weighted_counts: Dict[str, int] = {p.name: 0 for p in providers}
        self.decisions: List[RoutingDecision] = []
        self.timeline: List[Dict[str, Any]] = []
        self._rotation_origin: datetime = self.clock.now()

    # ---------- controles operacionais (painel/CLI) ----------
    def pause_provider(self, name: str) -> None:
        if name in self.providers:
            self._paused.add(name)

    def resume_provider(self, name: str) -> None:
        self._paused.discard(name)
        if name in self._breakers:
            self._breakers[name].reset()

    def is_paused(self, name: str) -> bool:
        return name in self._paused

    def force_provider(self, name: Optional[str]) -> None:
        self._forced_provider = name

    def get_forced_provider(self) -> Optional[str]:
        return self._forced_provider

    def circuit_state(self, name: str) -> CircuitState:
        cb = self._breakers.get(name)
        return cb.state if cb else CircuitState.CLOSED

    def set_cooldown(self, name: str, seconds: float) -> None:
        self._cooldown_until[name] = self.clock.now() + timedelta(seconds=max(0.0, seconds))

    def is_in_cooldown(self, name: str) -> bool:
        until = self._cooldown_until.get(name)
        if until is None:
            return False
        if self.clock.now() < until:
            return True
        del self._cooldown_until[name]
        return False

    # ---------- filtro duro ----------
    def _filter_candidates(
        self,
        req: TaskRequirements,
        *,
        ignore_tier: bool = False,
    ) -> Tuple[List[Tuple[ProviderAdapter, str, ModelCapabilities]], List[CandidateScore]]:
        eligible: List[Tuple[ProviderAdapter, str, ModelCapabilities]] = []
        rejected: List[CandidateScore] = []

        for prov in self.providers.values():
            models = [m.id for m in prov.config.models] or ["default"]
            for model_id in models:
                caps = prov.capabilities(model_id)
                reasons: List[str] = []

                if not prov.config.enabled:
                    reasons.append("provedor desativado")
                if prov.name in self._paused:
                    reasons.append("provedor pausado")
                if prov.name in req.excluded_providers:
                    reasons.append("excluído pela tarefa")
                if req.data_sensitivity not in prov.config.allowed_sensitivities:
                    reasons.append(f"política de dados bloqueia '{req.data_sensitivity.value}'")
                if (
                    req.data_sensitivity in (DataSensitivity.INTERNO, DataSensitivity.CONFIDENCIAL)
                    and prov.config.trains_on_user_data()
                ):
                    reasons.append(
                        f"privacidade: provedor com treina_com_seus_dados='{prov.config.treina_com_seus_dados}' "
                        f"não pode receber dados '{req.data_sensitivity.value}'"
                    )

                strategy = req.strategy_override or self.config.strategy
                if prov.config.camada == "paga":
                    if strategy == "somente-gratuito":
                        reasons.append("estratégia somente-gratuito bloqueia camada paga")
                    elif strategy == "gratuito-depois-pago" or self.free_mode.enabled:
                        if not self.free_mode.paid_confirmed:
                            reasons.append("camada paga bloqueada sem confirmação explícita do usuário")
                        elif self.paid_budget_usd is not None and self.paid_budget_usd <= 0.0:
                            reasons.append("orçamento pago é zero (paid_budget_usd=0)")
                        elif (
                            self.paid_budget_usd is not None
                            and self.quota_tracker.total_paid_cost_usd() >= self.paid_budget_usd
                        ):
                            reasons.append("teto de orçamento pago atingido")
                if (
                    prov.config.camada == "local"
                    and self.free_mode.enabled
                    and not self.free_mode.use_local_fallback
                ):
                    reasons.append("fallback local desativado no free_mode")

                if not self._breakers[prov.name].allow_request():
                    reasons.append("circuit breaker aberto")
                if self.is_in_cooldown(prov.name):
                    reasons.append("em cooldown após rate limit")
                if caps.context_window < req.min_context_tokens:
                    reasons.append(f"janela {caps.context_window} < {req.min_context_tokens}")
                if req.needs_tools and not caps.supports_tools:
                    reasons.append("não suporta ferramentas")
                if req.needs_vision and not caps.supports_vision:
                    reasons.append("não suporta visão")
                if req.needs_structured_output and not caps.supports_structured_output:
                    reasons.append("não suporta saída estruturada")
                if not ignore_tier and not caps.tier.meets(req.min_tier):
                    reasons.append(f"tier {caps.tier.value} abaixo do mínimo {req.min_tier.value}")

                ok_headroom, headroom_reason = self.quota_tracker.has_headroom(
                    prov.name, req.estimated_tokens
                )
                if not ok_headroom and headroom_reason:
                    reasons.append(headroom_reason)

                if reasons:
                    rejected.append(
                        CandidateScore(
                            provider=prov.name,
                            model=model_id,
                            score=-1.0,
                            eligible=False,
                            rejection_reasons=reasons,
                            reason="; ".join(reasons),
                        )
                    )
                else:
                    eligible.append((prov, model_id, caps))

        return eligible, rejected

    # ---------- pontuação ----------
    def _score_use_it_or_lose_it(
        self,
        eligible: List[Tuple[ProviderAdapter, str, ModelCapabilities]],
        req: TaskRequirements,
    ) -> List[CandidateScore]:
        w = self.config.weights
        raw_urgency: Dict[Tuple[str, str], float] = {}
        raw_cost: Dict[Tuple[str, str], float] = {}
        raw_lat: Dict[Tuple[str, str], float] = {}

        for prov, model_id, caps in eligible:
            windows = self.quota_tracker.get_provider_windows(prov.name)
            urgencies = []
            for ws in windows:
                if ws.usable_remaining_tokens is not None and ws.limit_tokens:
                    # Quanto maior a fração restante dividida pelo tempo até expirar, maior a urgência de usar
                    rem_frac = ws.usable_remaining_tokens / max(1, ws.limit_tokens)
                    hrs_left = max(1.0 / 60.0, ws.seconds_to_reset / 3600.0)
                    urgencies.append(rem_frac / hrs_left)
            raw_urgency[(prov.name, model_id)] = max(urgencies) if urgencies else 0.0
            raw_cost[(prov.name, model_id)] = caps.cost_input_per_1m + caps.cost_output_per_1m
            stats = self.quota_tracker.get_recent_stats(prov.name)
            raw_lat[(prov.name, model_id)] = stats["avg_latency_ms"] or caps.typical_latency_ms

        max_urg = max(raw_urgency.values(), default=0.0) or 1.0
        max_cost = max(raw_cost.values(), default=0.0) or 1.0
        max_lat = max(raw_lat.values(), default=0.0) or 1.0

        scored: List[CandidateScore] = []
        for prov, model_id, caps in eligible:
            key = (prov.name, model_id)
            u_norm = raw_urgency[key] / max_urg if raw_urgency[key] > 0 else 0.1

            # Burn-down: burn_rate_ratio < 1 => atrasado (acelerar = score alto); > 1 => adiantado (frear = score baixo)
            windows = self.quota_tracker.get_provider_windows(prov.name)
            burn_scores = []
            for ws in windows:
                if ws.limit_tokens:
                    if ws.elapsed_pct < 1.0:
                        burn_scores.append(0.5)
                    elif ws.burn_rate_ratio <= 1.0:
                        burn_scores.append(1.0 - 0.5 * ws.burn_rate_ratio)
                    else:
                        burn_scores.append(max(0.0, 0.5 / ws.burn_rate_ratio))
            burn_norm = min(burn_scores) if burn_scores else 0.5

            cost_norm = 1.0 - (raw_cost[key] / max_cost) if max_cost > 0 else 1.0
            lat_norm = 1.0 - (raw_lat[key] / max_lat) if max_lat > 0 else 0.5
            stats = self.quota_tracker.get_recent_stats(prov.name)
            err_norm = max(0.0, 1.0 - stats["error_rate"])
            qual_norm = caps.tier.rank() / 3.0
            aff_norm = 1.0 if prov.name in req.preferred_providers else 0.0

            rl = self.quota_tracker.get_rate_limit(prov.name)
            if rl and rl.limit_requests and rl.remaining_requests is not None:
                rl_norm = rl.remaining_requests / max(1, rl.limit_requests)
            else:
                rl_norm = 0.7

            emp_norm = (
                self.calibration_engine.empirical_score(prov.name, model_id, req.agent_name)
                if self.calibration_engine is not None
                else 0.65
            )
            breakdown = {
                "use_it_or_lose_it": round(u_norm * w.use_it_or_lose_it, 4),
                "burn_down": round(burn_norm * w.burn_down, 4),
                "cost": round(cost_norm * w.cost, 4),
                "latency": round(lat_norm * w.latency, 4),
                "error_rate": round(err_norm * w.error_rate, 4),
                "quality": round(qual_norm * w.quality, 4),
                "empirical_quality": round(emp_norm * w.empirical_quality, 4),
                "affinity": round(aff_norm * w.affinity, 4),
                "rate_limit_headroom": round(rl_norm * w.rate_limit_headroom, 4),
            }
            total = round(sum(breakdown.values()), 5)
            reason = (
                f"score={total:.3f} (expira={breakdown['use_it_or_lose_it']:.3f}, "
                f"ritmo={breakdown['burn_down']:.3f}, custo={breakdown['cost']:.3f})"
            )
            scored.append(
                CandidateScore(
                    provider=prov.name,
                    model=model_id,
                    score=total,
                    eligible=True,
                    breakdown=breakdown,
                    reason=reason,
                )
            )
        scored.sort(key=lambda c: c.score, reverse=True)
        return scored

    def _active_time_rotation_provider(self) -> Optional[str]:
        slots = self.config.time_rotation
        if not slots:
            return None
        total_min = sum(max(1, s.duration_minutes) for s in slots)
        elapsed_min = int(max(0.0, (self.clock.now() - self._rotation_origin).total_seconds()) // 60)
        pos = elapsed_min % total_min
        acc = 0
        for s in slots:
            acc += max(1, s.duration_minutes)
            if pos < acc:
                return s.provider
        return slots[0].provider

    def _rank_candidates(
        self,
        eligible: List[Tuple[ProviderAdapter, str, ModelCapabilities]],
        req: TaskRequirements,
        strategy: str,
    ) -> List[CandidateScore]:
        if strategy in _CUSTOM_STRATEGIES:
            return _CUSTOM_STRATEGIES[strategy](eligible, req, self)

        if self._forced_provider:
            forced = [c for c in eligible if c[0].name == self._forced_provider]
            if forced:
                others = [c for c in eligible if c[0].name != self._forced_provider]
                ranked_forced = self._score_use_it_or_lose_it(forced, req)
                for c in ranked_forced:
                    c.score += 10.0
                    c.reason = f"forçado pelo usuário ({c.reason})"
                return ranked_forced + self._score_use_it_or_lose_it(others, req)

        if strategy in ("somente-gratuito", "gratuito-depois-pago"):
            chain = self.free_mode.fallback_chain
            base_scored = self._score_use_it_or_lose_it(eligible, req)
            by_key = {(c.provider, c.model): c for c in base_scored}
            layer_bonus = {"gratuita": 100.0, "local": 50.0, "paga": 0.0}
            out: List[CandidateScore] = []
            for p, m, _ in eligible:
                c = by_key[(p.name, m)]
                bonus = layer_bonus.get(p.config.camada, 0.0)
                if p.name in chain:
                    bonus += max(0.0, 20.0 - chain.index(p.name))
                c.score = round(c.score + bonus, 5)
                c.breakdown["camada_free_bonus"] = bonus
                c.reason = f"{strategy} ({p.config.camada}; {c.reason})"
                out.append(c)
            out.sort(key=lambda x: x.score, reverse=True)
            return out

        if strategy == "fixo":
            target = self.config.fixed_provider or (req.preferred_providers[0] if req.preferred_providers else None)
            picked = [c for c in eligible if c[0].name == target] if target else eligible
            return [
                CandidateScore(provider=p.name, model=m, score=1.0, reason=f"estratégia fixa ({p.name})")
                for p, m, _ in picked
            ]

        if strategy == "rodizio-por-tempo":
            active = self._active_time_rotation_provider()
            scored = self._score_use_it_or_lose_it(eligible, req)
            for c in scored:
                if c.provider == active:
                    c.score += 5.0
                    c.reason = f"slot ativo de rodízio-por-tempo ({active})"
            scored.sort(key=lambda c: c.score, reverse=True)
            return scored

        if strategy == "rodizio-ponderado":
            scored = []
            for prov, model_id, _ in eligible:
                used = self._weighted_counts.get(prov.name, 0)
                ratio = used / max(0.01, prov.config.weight)
                score = round(1.0 / (1.0 + ratio), 5)
                scored.append(
                    CandidateScore(
                        provider=prov.name,
                        model=model_id,
                        score=score,
                        breakdown={"weighted_deficit": score},
                        reason=f"rodízio ponderado (usos={used}, peso={prov.config.weight})",
                    )
                )
            scored.sort(key=lambda c: c.score, reverse=True)
            return scored

        if strategy == "prioridade-com-fallback":
            scored = [
                CandidateScore(
                    provider=p.name,
                    model=m,
                    score=float(-p.config.priority),
                    breakdown={"priority": float(-p.config.priority)},
                    reason=f"prioridade={p.config.priority}",
                )
                for p, m, _ in eligible
            ]
            scored.sort(key=lambda c: c.score, reverse=True)
            return scored

        if strategy == "menor-custo":
            scored = [
                CandidateScore(
                    provider=p.name,
                    model=m,
                    score=round(-(caps.cost_input_per_1m + caps.cost_output_per_1m), 6),
                    breakdown={"cost_sum": round(caps.cost_input_per_1m + caps.cost_output_per_1m, 4)},
                    reason=f"custo/1M=${caps.cost_input_per_1m + caps.cost_output_per_1m:.2f}",
                )
                for p, m, caps in eligible
            ]
            scored.sort(key=lambda c: c.score, reverse=True)
            return scored

        if strategy == "melhor-qualidade":
            scored = []
            for p, m, caps in eligible:
                stats = self.quota_tracker.get_recent_stats(p.name)
                sc = round(caps.tier.rank() * 10.0 - stats["error_rate"] * 2.0, 4)
                scored.append(
                    CandidateScore(
                        provider=p.name,
                        model=m,
                        score=sc,
                        breakdown={"tier": float(caps.tier.rank())},
                        reason=f"tier={caps.tier.value}",
                    )
                )
            scored.sort(key=lambda c: c.score, reverse=True)
            return scored

        # padrão: aproveitar-cota (com bônus gratuito-primeiro quando free_mode estiver ativo)
        scored = self._score_use_it_or_lose_it(eligible, req)
        if self.free_mode.enabled:
            prov_map = {p.name: p.config.camada for p, _, _ in eligible}
            for c in scored:
                cam = prov_map.get(c.provider, "paga")
                if cam == "gratuita":
                    c.score = round(c.score + 2.0, 5)
                    c.breakdown["gratuito_primeiro"] = 2.0
                elif cam == "local":
                    c.score = round(c.score + 1.0, 5)
                    c.breakdown["gratuito_primeiro"] = 1.0
            scored.sort(key=lambda x: x.score, reverse=True)
        return scored

    def select(self, req: TaskRequirements) -> RoutingDecision:
        """Retorna a lista ordenada de candidatos elegíveis e o motivo da escolha."""
        strategy = req.strategy_override or self.config.strategy
        eligible, rejected = self._filter_candidates(req, ignore_tier=False)
        degraded = False

        if not eligible:
            # Verifica se existe provedor disponível abaixo do tier mínimo
            lower_eligible, _ = self._filter_candidates(req, ignore_tier=True)
            if lower_eligible:
                if not self.config.allow_quality_degradation:
                    avail_tiers = sorted({c[2].tier.value for c in lower_eligible})
                    raise QualityDegradationError(
                        f"Nenhum provedor atende o tier mínimo {req.min_tier.value}; disponíveis apenas: {avail_tiers}. "
                        "Habilite allow_quality_degradation para degradar explicitamente.",
                        required_tier=req.min_tier.value,
                        available_tiers=avail_tiers,
                    )
                eligible = lower_eligible
                degraded = True
            else:
                reasons_map: Dict[str, List[str]] = {}
                for r in rejected:
                    reasons_map.setdefault(r.provider, []).extend(r.rejection_reasons)
                raise NoAvailableProviderError(
                    "Nenhum provedor elegível disponível no momento.",
                    next_reset_at=self.quota_tracker.next_reset_at(),
                    reasons=reasons_map,
                )

        ranked = self._rank_candidates(eligible, req, strategy)
        if not ranked:
            raise NoAvailableProviderError(
                f"Estratégia '{strategy}' não encontrou candidato elegível.",
                next_reset_at=self.quota_tracker.next_reset_at(),
            )

        best = ranked[0]
        decision = RoutingDecision(
            timestamp=self.clock.now(),
            strategy=strategy,
            agent_name=req.agent_name,
            chosen_provider=best.provider,
            chosen_model=best.model,
            candidates=ranked + rejected,
            reason=f"{best.provider}/{best.model}: {best.reason}" + (" [DEGRADADO]" if degraded else ""),
            degraded=degraded,
        )
        return decision

    # ---------- execução com failover transparente ----------
    async def execute_with_failover(
        self,
        request_builder: Callable[[str], CompletionRequest],
        requirements: TaskRequirements,
        *,
        task_id: Optional[str] = None,
    ) -> Tuple[CompletionResponse, RoutingDecision]:
        """Executa uma chamada com failover automático, backoff com jitter e circuit breaker."""
        decision = self.select(requirements)
        eligible_candidates = [c for c in decision.candidates if c.eligible]
        errors: List[str] = []

        for idx, cand in enumerate(eligible_candidates):
            prov = self.providers[cand.provider]
            cb = self._breakers[cand.provider]
            if not cb.allow_request():
                continue

            req = request_builder(cand.model)
            attempts = self.config.max_retries_per_provider + 1
            for attempt in range(attempts):
                reservation_id = self.quota_tracker.try_reserve(cand.provider, requirements.estimated_tokens)
                if reservation_id is None:
                    errors.append(f"{cand.provider}: sem folga para reserva atômica")
                    break
                try:
                    async with self._semaphores[cand.provider]:
                        resp = await prov.complete(req)
                    cb.record_success()
                    self._weighted_counts[cand.provider] = self._weighted_counts.get(cand.provider, 0) + 1
                    self.quota_tracker.release_reservation(reservation_id)
                    reservation_id = None
                    self.quota_tracker.record_usage(
                        cand.provider,
                        cand.model,
                        resp.usage,
                        agent=requirements.agent_name,
                        task_id=task_id,
                        latency_ms=resp.latency_ms,
                        success=True,
                        rate_limit=resp.rate_limit,
                    )
                    decision.chosen_provider = cand.provider
                    decision.chosen_model = cand.model
                    if idx > 0:
                        decision.reason = f"failover para {cand.provider}/{cand.model} após falhas: {'; '.join(errors)}"
                    self._record_decision(decision, task_id=task_id, failover=idx > 0)
                    return resp, decision
                except QuotaExhaustedError as exc:
                    self.quota_tracker.release_reservation(reservation_id)
                    self.quota_tracker.mark_exhausted(cand.provider, exc.reset_at)
                    self.quota_tracker.record_usage(
                        cand.provider,
                        cand.model,
                        TokenUsage(),
                        agent=requirements.agent_name,
                        task_id=task_id,
                        success=False,
                    )
                    errors.append(f"{cand.provider}: cota esgotada")
                    self._record_timeline_event(cand.provider, cand.model, "quota_exhausted", str(exc), task_id)
                    break  # troca imediatamente para o próximo provedor

                except RateLimitedError as exc:
                    self.quota_tracker.release_reservation(reservation_id)
                    delay = exc.retry_after if exc.retry_after is not None else min(10.0, (2 ** attempt) + random.uniform(0.05, 0.3))
                    self.set_cooldown(cand.provider, delay)
                    errors.append(f"{cand.provider}: rate limit ({delay:.1f}s)")
                    self._record_timeline_event(cand.provider, cand.model, "rate_limited", str(exc), task_id)
                    if attempt + 1 < attempts and len(eligible_candidates) == 1:
                        await self._sleep(delay)
                        continue
                    break  # se há outro provedor, faz failover rápido

                except (OverloadedError, ProviderTimeoutError) as exc:
                    self.quota_tracker.release_reservation(reservation_id)
                    cb.record_failure()
                    self.quota_tracker.record_usage(
                        cand.provider,
                        cand.model,
                        TokenUsage(),
                        agent=requirements.agent_name,
                        task_id=task_id,
                        success=False,
                    )
                    errors.append(f"{cand.provider}: {exc.raw_message}")
                    self._record_timeline_event(cand.provider, cand.model, "error", str(exc), task_id)
                    if attempt + 1 < attempts and cb.allow_request():
                        backoff = min(8.0, (0.5 * (2 ** attempt)) + random.uniform(0.05, 0.25))
                        await self._sleep(backoff)
                        continue
                    break

                except AuthError as exc:
                    self.quota_tracker.release_reservation(reservation_id)
                    cb.record_failure(force_open=True)
                    errors.append(f"{cand.provider}: auth error")
                    self._record_timeline_event(cand.provider, cand.model, "auth_error", str(exc), task_id)
                    break

                except (InvalidRequestError, ContentBlockedError):
                    self.quota_tracker.release_reservation(reservation_id)
                    raise  # erro de entrada/conteúdo não deve ser mascarado por failover silencioso

                except ProviderError as exc:
                    self.quota_tracker.release_reservation(reservation_id)
                    cb.record_failure()
                    errors.append(f"{cand.provider}: {exc.raw_message}")
                    self._record_timeline_event(cand.provider, cand.model, "provider_error", str(exc), task_id)
                    break

        raise NoAvailableProviderError(
            f"Todos os candidatos falharam: {'; '.join(errors)}",
            next_reset_at=self.quota_tracker.next_reset_at(),
        )

    async def stream_with_failover(
        self,
        request_builder: Callable[[str], CompletionRequest],
        requirements: TaskRequirements,
        *,
        task_id: Optional[str] = None,
        on_chunk: Optional[Callable[[StreamChunk, str, str], None]] = None,
    ) -> Tuple[CompletionResponse, RoutingDecision]:
        """Executa chamada em streaming emitindo cada StreamChunk em tempo real com failover."""
        decision = self.select(requirements)
        eligible_candidates = [c for c in decision.candidates if c.eligible]
        errors: List[str] = []

        for idx, cand in enumerate(eligible_candidates):
            prov = self.providers[cand.provider]
            cb = self._breakers[cand.provider]
            if not cb.allow_request():
                continue

            reservation_id = self.quota_tracker.try_reserve(cand.provider, requirements.estimated_tokens)
            if reservation_id is None:
                errors.append(f"{cand.provider}: sem folga para reserva atômica")
                continue

            req = request_builder(cand.model)
            text_parts: List[str] = []
            blocks: List[ContentBlock] = []
            finish_reason = "end_turn"
            final_usage = TokenUsage()
            try:
                async with self._semaphores[cand.provider]:
                    async for chunk in prov.stream(req):
                        if chunk.text_delta:
                            text_parts.append(chunk.text_delta)
                        if chunk.tool_use is not None:
                            blocks.append(chunk.tool_use)
                        if chunk.finish_reason:
                            finish_reason = chunk.finish_reason
                        if chunk.usage is not None:
                            final_usage = chunk.usage
                        if on_chunk is not None:
                            on_chunk(chunk, cand.provider, cand.model)

                if text_parts:
                    blocks.insert(0, TextBlock(text="".join(text_parts)))
                cb.record_success()
                self._weighted_counts[cand.provider] = self._weighted_counts.get(cand.provider, 0) + 1
                self.quota_tracker.release_reservation(reservation_id)
                self.quota_tracker.record_usage(
                    cand.provider,
                    cand.model,
                    final_usage,
                    agent=requirements.agent_name,
                    task_id=task_id,
                    success=True,
                )
                resp = CompletionResponse(
                    content=blocks,
                    stop_reason=finish_reason,
                    usage=final_usage,
                    model=cand.model,
                    provider=cand.provider,
                )
                decision.chosen_provider = cand.provider
                decision.chosen_model = cand.model
                if idx > 0:
                    decision.reason = f"failover stream para {cand.provider}/{cand.model} após: {'; '.join(errors)}"
                self._record_decision(decision, task_id=task_id, failover=idx > 0)
                return resp, decision

            except QuotaExhaustedError as exc:
                self.quota_tracker.release_reservation(reservation_id)
                self.quota_tracker.mark_exhausted(cand.provider, exc.reset_at)
                errors.append(f"{cand.provider}: cota esgotada")
            except RateLimitedError as exc:
                self.quota_tracker.release_reservation(reservation_id)
                self.set_cooldown(cand.provider, exc.retry_after or 5.0)
                errors.append(f"{cand.provider}: rate limit")
            except (OverloadedError, ProviderTimeoutError) as exc:
                self.quota_tracker.release_reservation(reservation_id)
                cb.record_failure()
                errors.append(f"{cand.provider}: {exc.raw_message}")
            except AuthError:
                self.quota_tracker.release_reservation(reservation_id)
                cb.record_failure(force_open=True)
                errors.append(f"{cand.provider}: auth error")
            except (InvalidRequestError, ContentBlockedError):
                self.quota_tracker.release_reservation(reservation_id)
                raise
            except ProviderError as exc:
                self.quota_tracker.release_reservation(reservation_id)
                cb.record_failure()
                errors.append(f"{cand.provider}: {exc.raw_message}")

        raise NoAvailableProviderError(
            f"Todos os candidatos falharam no streaming: {'; '.join(errors)}",
            next_reset_at=self.quota_tracker.next_reset_at(),
        )

    def _record_decision(self, decision: RoutingDecision, *, task_id: Optional[str], failover: bool) -> None:
        self.decisions.append(decision)
        if len(self.decisions) > 500:
            self.decisions = self.decisions[-500:]
        if self.on_decision:
            self.on_decision(decision)
        self._record_timeline_event(
            decision.chosen_provider or "nenhum",
            decision.chosen_model or "",
            "failover" if failover else "call",
            decision.reason,
            task_id,
            agent=decision.agent_name,
        )

    def _record_timeline_event(
        self,
        provider: str,
        model: str,
        kind: str,
        detail: str,
        task_id: Optional[str],
        agent: Optional[str] = None,
    ) -> None:
        ev = {
            "timestamp": self.clock.now().isoformat(),
            "provider": provider,
            "model": model,
            "kind": kind,
            "detail": detail,
            "task_id": task_id,
            "agent": agent,
        }
        self.timeline.append(ev)
        if len(self.timeline) > 1000:
            self.timeline = self.timeline[-1000:]
        if self.on_timeline:
            self.on_timeline(ev)

    # ---------- modo sombra (dry-run) ----------
    def dry_run_plan(self, items: List[Tuple[str, TaskRequirements]]) -> Dict[str, Any]:
        """Simula o roteamento de um plano sem chamar nenhuma API."""
        projected_by_provider: Dict[str, Dict[str, Any]] = {}
        step_routes: List[Dict[str, Any]] = []
        warnings: List[str] = []

        # Mantém consumo simulado acumulado por provedor para validar se cabe na cota
        sim_used: Dict[str, int] = {}
        for step_id, req in items:
            try:
                dec = self.select(req)
                prov_name = dec.chosen_provider or ""
                model_id = dec.chosen_model or ""
                prov = self.providers[prov_name]
                caps = prov.capabilities(model_id)
                est_tokens = max(1, req.estimated_tokens)
                est_cost = (est_tokens * 0.6 / 1_000_000.0) * caps.cost_input_per_1m + (
                    est_tokens * 0.4 / 1_000_000.0
                ) * caps.cost_output_per_1m

                sim_used[prov_name] = sim_used.get(prov_name, 0) + est_tokens
                windows = self.quota_tracker.get_provider_windows(prov_name)
                for ws in windows:
                    if ws.usable_remaining_tokens is not None and sim_used[prov_name] > ws.usable_remaining_tokens:
                        warnings.append(
                            f"Passo {step_id}: consumo simulado ({sim_used[prov_name]}) excede folga útil de "
                            f"{prov_name}/{ws.window_name} ({ws.usable_remaining_tokens} tokens)."
                        )

                slot = projected_by_provider.setdefault(
                    prov_name, {"tokens": 0, "cost_usd": 0.0, "steps": [], "confidence": "estimado"}
                )
                slot["tokens"] += est_tokens
                slot["cost_usd"] = round(slot["cost_usd"] + est_cost, 6)
                slot["steps"].append(step_id)
                step_routes.append(
                    {
                        "step_id": step_id,
                        "provider": prov_name,
                        "model": model_id,
                        "estimated_tokens": est_tokens,
                        "estimated_cost_usd": round(est_cost, 6),
                        "reason": dec.reason,
                    }
                )
            except (NoAvailableProviderError, QualityDegradationError) as exc:
                warnings.append(f"Passo {step_id}: {exc}")
                step_routes.append({"step_id": step_id, "provider": None, "error": str(exc)})

        return {
            "fits_quota": len(warnings) == 0,
            "confidence": "estimado",
            "by_provider": projected_by_provider,
            "steps": step_routes,
            "warnings": warnings,
        }
