const TOKEN = window.__EVA_ORCH_TOKEN__ || "";
let STATE = null;
let EVENTS = [];
let EDITING_PROVIDER = null;

const STATE_CLASS = { saudavel: "ok", degradado: "warn", limitado: "limit", indisponivel: "err", pausado: "pause" };
const PROV_COLORS = ["#38bdf8", "#818cf8", "#34d399", "#fbbf24", "#f87171", "#f472b6"];

function esc(str) {
  return String(str ?? "").replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}

function toast(msg) {
  const wrap = document.getElementById("toast-container");
  if (!wrap) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function setStale(isStale) {
  const b = document.getElementById("stale-banner");
  if (b) b.classList.toggle("hidden", !isStale);
}

async function api(path, opts = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;
  const res = await fetch(path, { ...opts, headers });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  return res.json();
}

function fmtSeconds(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h > 0 ? `${h}h ${m}m` : (m > 0 ? `${m}m ${r}s` : `${r}s`);
}

function providerColor(name) {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) % PROV_COLORS.length;
  return PROV_COLORS[Math.abs(h)];
}

function renderKPIs() {
  if (!STATE) return;
  const provs = STATE.providers || [];
  const healthy = provs.filter(p => p.state === "saudavel").length;
  const fq = STATE.free_quota || { daily_utilization_pct: 0, daily_remaining_tokens: 0, confidence: "estimado" };
  const totalCost = Object.values((STATE.costs || {}).by_provider || {}).reduce((acc, v) => acc + (v.cost_usd || 0), 0);
  const totalToks = Object.values((STATE.costs || {}).by_provider || {}).reduce((acc, v) => acc + (v.tokens || 0), 0);

  document.getElementById("kpi-strip").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">Provedores Ativos</div>
      <div class="kpi-value num">${healthy} / ${provs.length}</div>
      <div class="kpi-sub">Proxy OpenAI pronto em /v1</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Cota Gratuita Usada Hoje <span class="badge-conf">${esc(fq.confidence)}</span></div>
      <div class="kpi-value num">${fq.daily_utilization_pct}%</div>
      <div class="kpi-sub num">${(fq.daily_remaining_tokens || 0).toLocaleString()} tokens livres hoje</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Execuções Registradas</div>
      <div class="kpi-value num">${(STATE.runs || []).length}</div>
      <div class="kpi-sub num">${Math.round(totalToks).toLocaleString()} tokens processados</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Custo Estimado <span class="badge-conf">estimado</span></div>
      <div class="kpi-value num">$${totalCost.toFixed(5)}</div>
      <div class="kpi-sub">${(STATE.alerts || []).length} alerta(s) registrado(s)</div>
    </div>`;
}

function renderOverview() {
  if (!STATE) return;
  renderKPIs();
  document.getElementById("strategy-pill").textContent = `estrategia: ${STATE.strategy}`;
  document.getElementById("cfg-strategy").value = STATE.strategy;
  document.getElementById("cfg-approve").value = STATE.policies.approve_mode;
  document.getElementById("cfg-degrade").checked = !!STATE.scheduler_config.allow_quality_degradation;

  const grid = document.getElementById("providers-grid");
  grid.innerHTML = "";
  for (const p of STATE.providers) {
    const cls = STATE_CLASS[p.state] || "pause";
    const windowsHtml = (p.windows || []).map(w => {
      const reservePos = Math.max(0, 100 - (w.safety_reserve_pct || 0));
      const barCls = w.used_pct >= 85 ? "err" : (w.used_pct >= 70 ? "warn" : "");
      const lim = w.limit_tokens != null
        ? `${w.used_tokens.toLocaleString()} / ${w.limit_tokens.toLocaleString()} tok`
        : `${w.used_tokens.toLocaleString()} tok (sem limite)`;
      return `
        <div class="win-block">
          <div style="display:flex;justify-content:space-between;font-size:.8rem;align-items:center;">
            <span><strong>${esc(w.window_name)}</strong> (${esc(w.period)})<span class="badge-conf">${esc(w.confidence)}</span></span>
            <span class="num">${w.used_pct}% · renova em ${fmtSeconds(w.seconds_to_reset)}</span>
          </div>
          <div class="bar-wrap">
            <div class="bar-fill ${barCls}" style="width:${Math.min(100, w.used_pct)}%"></div>
            ${w.limit_tokens != null ? `<div class="bar-reserve" style="left:${reservePos}%" title="Reserva de segurança (${w.safety_reserve_pct}%)"></div>` : ""}
          </div>
          <div class="muted num">${lim} — ${esc(w.projection)}</div>
        </div>`;
    }).join("");

    const rl = p.rate_limit
      ? `RPM: ${p.rate_limit.remaining_requests ?? "?"}/${p.rate_limit.limit_requests ?? "?"} · TPM: ${p.rate_limit.remaining_tokens ?? "?"}`
      : "RPM/TPM: aguardando headers da API";
    const privLabel = p.trains_on_user_data ? `treina: ${esc(p.treina_com_seus_dados)}` : "privado (não treina)";

    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div class="card-head">
        <div class="provider-title">
          <strong>${esc(p.name)}</strong>
          <span class="pill layer-${esc(p.camada)}">${esc(p.camada)}</span>
          ${p.forced ? `<span class="pill warn">forçado</span>` : ""}
        </div>
        <span class="pill ${cls}"><span class="dot"></span>${esc(p.state)}</span>
      </div>
      <div class="muted">${esc(p.reason)}</div>
      <div class="muted" style="margin-top:.25rem;">Modelos: <code>${esc(p.models.join(", "))}</code> · ${privLabel}</div>
      ${windowsHtml}
      <div class="meta num">
        <span>CB: <strong>${esc(p.circuit_breaker)}</strong></span>
        <span>Latência: ${p.stats.avg_latency_ms}ms</span>
        <span>Erros: ${(p.stats.error_rate * 100).toFixed(1)}%</span>
        <span>Custo: $${p.stats.cost_usd.toFixed(5)} <span class="badge-conf">estimado</span></span>
      </div>
      <div class="muted" style="margin-top:.3rem;font-size:.76rem;">${rl}</div>
      <div class="btn-row">
        <button class="btn sm" onclick="togglePause('${esc(p.name)}', ${p.paused})">${p.paused ? "Retomar" : "Pausar"}</button>
        <button class="btn sm" onclick="forceProvider('${p.forced ? "none" : esc(p.name)}')">${p.forced ? "Desforçar" : "Forçar"}</button>
        <button class="btn sm" onclick="openQuotaModal('${esc(p.name)}')">Editar Cota</button>
        <button class="btn sm" onclick="testProvider('${esc(p.name)}')">Testar</button>
      </div>`;
    grid.appendChild(card);
  }
}

function renderFreeMode() {
  if (!STATE || !STATE.free_quota) return;
  const fq = STATE.free_quota;
  const fm = STATE.free_mode || {};
  document.getElementById("free-summary").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">Cota Gratuita Aproveitada Hoje <span class="badge-conf">${esc(fq.confidence)}</span></div>
      <div class="kpi-value num">${fq.daily_utilization_pct}%</div>
      <div class="kpi-sub num">Restante: ${fq.daily_remaining_tokens.toLocaleString()} / ${fq.daily_limit_tokens.toLocaleString()} tokens</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Política ao Esgotar Tudo</div>
      <div class="kpi-value" style="font-size:1.15rem;">${esc(fm.on_exhausted || "esperar-renovacao")}</div>
      <div class="kpi-sub">Fallback local: ${fm.use_local_fallback ? "ativo" : "desligado"} · Pago confirmado: ${fm.paid_confirmed ? "sim" : "não"}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Próxima Renovação</div>
      <div class="kpi-value mono" style="font-size:1rem;">${esc(fq.next_reset_at || "indefinida")}</div>
      <div class="kpi-sub">Checkpoint automático com --auto-resume</div>
    </div>`;
  const chain = fm.fallback_chain || [];
  document.getElementById("free-chain").innerHTML = chain.length
    ? chain.map((name, i) => `<div class="list-item"><span class="pill" style="margin-right:.5rem;">#${i + 1}</span><strong>${esc(name)}</strong></div>`).join("")
    : `<div class="muted">Nenhuma cadeia de fallback configurada.</div>`;
}

function renderAgentsAndDecisions() {
  if (!STATE) return;
  const active = document.getElementById("active-tasks");
  active.innerHTML = STATE.active_tasks.length
    ? STATE.active_tasks.map(t => `<div class="list-item"><span class="pill ok"><span class="dot"></span>ativo</span> <strong>${esc(t.agent)}</strong> executando <code>${esc(t.step_id)}</code>: ${esc(t.task)}</div>`).join("")
    : `<div class="muted">Nenhum agente em execução neste momento.</div>`;

  document.getElementById("agents-list").innerHTML = STATE.agents.map(a => `
    <div class="card">
      <div class="card-head"><strong>${esc(a.name)}</strong><span class="pill">Tier >= ${esc(a.min_tier)}</span></div>
      <div class="muted">${esc(a.description)}</div>
      <div class="meta"><span>Sensibilidade: ${esc(a.data_sensitivity)}</span><span>Tools: ${esc(a.tools.join(", ") || "-")}</span>${a.reviewed_by ? `<span>Revisor: ${esc(a.reviewed_by)}</span>` : ""}</div>
    </div>`).join("");

  document.getElementById("decisions-list").innerHTML = (STATE.recent_decisions || []).slice().reverse().map((d, i) => `
    <div class="list-item">
      <div style="cursor:pointer" onclick="document.getElementById('dec-${i}').classList.toggle('hidden')">
        <strong>${esc(d.agent_name || "sistema")}</strong> -> <code>${esc(d.chosen_provider)}/${esc(d.chosen_model)}</code>
        <span class="muted">(${esc(d.strategy)}) — ${esc(d.reason)}</span>
      </div>
      <pre id="dec-${i}" class="code hidden" style="margin-top:.6rem;">${esc(JSON.stringify(d.candidates, null, 2))}</pre>
    </div>`).join("") || `<div class="muted">Nenhuma decisão registrada ainda.</div>`;
}

function renderTimeline() {
  if (!STATE) return;
  const zoom = Number(document.getElementById("timeline-zoom").value || 2);
  const bar = document.getElementById("timeline-bar");
  const tl = STATE.timeline || [];
  bar.innerHTML = tl.length
    ? tl.map(ev => `<div class="tl-seg" style="background:${providerColor(ev.provider)};min-width:${zoom * 40}px" title="${esc(ev.timestamp)} · ${esc(ev.detail)}">${esc(ev.provider)} (${esc(ev.kind)})</div>`).join("")
    : `<div class="muted">Sem eventos de rodízio ainda.</div>`;
  document.getElementById("timeline-log").innerHTML = tl.slice().reverse().slice(0, 30).map(ev =>
    `<div class="list-item"><code>${esc(ev.timestamp)}</code> <strong>${esc(ev.provider)}</strong> <span class="pill">${esc(ev.kind)}</span> — ${esc(ev.detail)}</div>`
  ).join("");
}

function renderRuns() {
  if (!STATE) return;
  document.getElementById("runs-list").innerHTML = (STATE.runs || []).map(r => `
    <div class="list-item" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:.5rem;">
      <div><code>${esc(r.run_id)}</code> <span class="pill ok">${esc(r.status)}</span> — ${esc(r.objetivo)}</div>
      <div class="btn-row" style="margin:0;">
        <button class="btn sm" onclick="openRun('${esc(r.run_id)}')">Ver DAG</button>
        <a class="btn sm" href="/api/runs/${encodeURIComponent(r.run_id)}/report?fmt=md&token=${encodeURIComponent(TOKEN)}" target="_blank">MD</a>
        <a class="btn sm" href="/api/runs/${encodeURIComponent(r.run_id)}/report?fmt=html&token=${encodeURIComponent(TOKEN)}" target="_blank">HTML</a>
      </div>
    </div>`).join("") || `<div class="muted">Nenhuma execução registrada.</div>`;
}

async function openRun(runId) {
  const r = await api(`/api/runs/${encodeURIComponent(runId)}`);
  const box = document.getElementById("run-detail");
  box.classList.remove("hidden");
  const nodes = (r.plano || []).map(s => {
    const cp = (r.checkpoints || {})[s.id];
    const prov = (r.providers_used || {})[s.id] || "-";
    return `<div class="dag-node"><strong>${esc(s.id)}</strong> (${esc(s.agent)})<br/><span class="muted">deps: ${esc((s.depends_on || []).join(",") || "-")} · ${esc(prov)} · ${esc(cp ? cp.status : "pendente")}</span></div>`;
  }).join(" -> ");
  box.innerHTML = `
    <div class="card-head"><h3>Execução ${esc(r.run_id)}</h3><span class="pill ok">${esc(r.status)}</span></div>
    <div>${nodes}</div>
    <div class="btn-row">
      <button class="btn sm" onclick="resumeRun('${esc(r.run_id)}')">Retomar</button>
      <button class="btn sm" onclick="cancelRun('${esc(r.run_id)}')">Cancelar</button>
    </div>
    <h3>Resultado Final</h3>
    <pre class="code">${esc(r.final || "(em andamento)")}</pre>`;
}

function renderCosts() {
  if (!STATE) return;
  const renderBars = (targetId, data) => {
    const entries = Object.entries(data || {});
    const maxTok = Math.max(1, ...entries.map(([, v]) => v.tokens || 0));
    document.getElementById(targetId).innerHTML = entries.length ? entries.map(([k, v]) => `
      <div style="margin-bottom:.75rem;">
        <div style="display:flex;justify-content:space-between;font-size:.83rem;">
          <strong>${esc(k)}</strong><span class="num">${Math.round(v.tokens).toLocaleString()} tok · $${v.cost_usd.toFixed(5)} (${Math.round(v.calls)} chamadas)</span>
        </div>
        <div class="bar-wrap"><div class="bar-fill" style="width:${(v.tokens / maxTok) * 100}%"></div></div>
      </div>`).join("") : `<div class="muted">Sem consumo registrado.</div>`;
  };
  renderBars("chart-providers", STATE.costs.by_provider);
  renderBars("chart-agents", STATE.costs.by_agent);
}

function renderAlertsAndEvents() {
  if (!STATE) return;
  document.getElementById("alerts-list").innerHTML = (STATE.alerts || []).map(a =>
    `<div class="list-item"><span class="pill warn">${a.threshold_pct}%</span> <strong>${esc(a.provider)}</strong> — ${esc(a.message)}</div>`
  ).join("") || `<div class="muted">Nenhum alerta emitido.</div>`;

  const q = (document.getElementById("log-filter").value || "").toLowerCase();
  const filtered = EVENTS.filter(e => !q || JSON.stringify(e).toLowerCase().includes(q));
  document.getElementById("events-list").innerHTML = filtered.slice().reverse().slice(0, 60).map(e =>
    `<div class="list-item"><code>${esc(e.timestamp || "")}</code> <span class="pill">${esc(e.type)}</span> <span class="muted mono">${esc(JSON.stringify(e))}</span></div>`
  ).join("") || `<div class="muted">Sem eventos no log.</div>`;
}

async function renderCalibration() {
  try {
    const cal = await api("/api/calibration");
    document.getElementById("cal-leaderboard").innerHTML = (cal.leaderboard || []).length
      ? cal.leaderboard.map(x => `
        <div class="list-item">
          <strong>${esc(x.provider)}/${esc(x.model)}</strong> (${esc(x.agent)})
          <span class="pill ${x.drift_detected ? "err" : "ok"}">score=${x.empirical_score}</span>
          <div class="muted num">Amostras: ${x.samples} · 1ª passada: ${(x.first_pass_rate * 100).toFixed(0)}% · Nota: ${x.avg_review_score}/10 · Retrabalho: ${x.rework_multiplier}x${x.drift_detail ? ` · DRIFT: ${esc(x.drift_detail)}` : ""}</div>
        </div>`).join("")
      : `<div class="muted">Sem observações de calibração ainda. Execute tarefas para calibrar automaticamente.</div>`;
    document.getElementById("cal-recs").innerHTML = (cal.recommendations || []).length
      ? cal.recommendations.map(r => `
        <div class="list-item">
          <span class="pill ${r.verdict === "PROMOVER" ? "ok" : "warn"}">${esc(r.verdict)}</span>
          <strong>${esc(r.agent)}</strong>: <code>${esc(r.candidate_provider)}/${esc(r.candidate_model)}</code> vs <code>${esc(r.primary_provider)}/${esc(r.primary_model)}</code>
          <div class="muted">${esc(r.reason)}</div>
        </div>`).join("")
      : `<div class="muted">Nenhum teste canário registrado ainda.</div>`;
  } catch (_) {}
}

async function refresh() {
  try {
    STATE = await api("/api/overview");
    EVENTS = await api("/api/events/history?limit=100");
    setStale(false);
    renderOverview();
    renderFreeMode();
    renderAgentsAndDecisions();
    renderTimeline();
    renderRuns();
    renderCosts();
    renderAlertsAndEvents();
    renderCalibration();
  } catch (err) {
    setStale(true);
  }
}

async function togglePause(name, paused) {
  await api(`/api/providers/${encodeURIComponent(name)}/${paused ? "resume" : "pause"}`, { method: "POST" });
  toast(`Provedor ${name} ${paused ? "retomado" : "pausado"}.`);
  await refresh();
}
async function forceProvider(name) {
  await api(`/api/providers/${encodeURIComponent(name)}/force`, { method: "POST" });
  toast(name === "none" ? "Provedor forçado removido." : `Provedor ${name} priorizado.`);
  await refresh();
}
function openQuotaModal(name) {
  EDITING_PROVIDER = name;
  const prov = (STATE.providers || []).find(p => p.name === name);
  const curLim = (prov && prov.windows[0] && prov.windows[0].limit_tokens) || 500000;
  document.getElementById("quota-modal-title").textContent = `Editar Cota — ${name}`;
  document.getElementById("quota-modal-input").value = curLim;
  document.getElementById("quota-modal").classList.remove("hidden");
}
document.getElementById("quota-modal-cancel").onclick = () => {
  document.getElementById("quota-modal").classList.add("hidden");
};
document.getElementById("quota-modal-save").onclick = async () => {
  if (!EDITING_PROVIDER) return;
  const val = Number(document.getElementById("quota-modal-input").value);
  const prov = (STATE.providers || []).find(p => p.name === EDITING_PROVIDER);
  const wname = (prov && prov.windows[0]) ? prov.windows[0].window_name : "diaria";
  await api(`/api/providers/${encodeURIComponent(EDITING_PROVIDER)}/quota`, {
    method: "POST",
    body: JSON.stringify({ window_name: wname, token_limit: val }),
  });
  document.getElementById("quota-modal").classList.add("hidden");
  toast(`Cota de ${EDITING_PROVIDER} atualizada para ${val.toLocaleString()} tokens.`);
  await refresh();
};

async function testProvider(name) {
  const res = await api(`/api/providers/${encodeURIComponent(name)}/test`, { method: "POST" });
  toast(`Teste ${name}: ${res.ok ? "OK" : "FALHA"} — ${res.message} (${res.latency_ms.toFixed(1)}ms)`);
}
async function resumeRun(id) { await api(`/api/runs/${encodeURIComponent(id)}/resume`, { method: "POST" }); toast(`Execução ${id} retomada.`); await refresh(); }
async function cancelRun(id) { await api(`/api/runs/${encodeURIComponent(id)}/cancel`, { method: "POST" }); toast(`Execução ${id} cancelada.`); await refresh(); }

document.getElementById("tabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".tab");
  if (!btn) return;
  document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
  document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
  btn.classList.add("active");
  document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
});

document.getElementById("btn-theme").onclick = () => {
  const cur = document.documentElement.getAttribute("data-theme");
  document.documentElement.setAttribute("data-theme", cur === "dark" ? "light" : "dark");
};
document.getElementById("btn-refresh").onclick = () => { refresh(); toast("Dados atualizados."); };
document.getElementById("btn-reconcile").onclick = async () => {
  const res = await api("/api/quota/reconcile", { method: "POST" });
  toast(`Reconciliação concluída (${(res.reconciled || []).length} ajustes via API).`);
  await refresh();
};
document.getElementById("timeline-zoom").oninput = renderTimeline;
document.getElementById("log-filter").oninput = renderAlertsAndEvents;

async function triggerQuickRun(dryRun) {
  const obj = document.getElementById("quick-objective").value.trim();
  if (!obj) { toast("Digite um objetivo antes de executar."); return; }
  const box = document.getElementById("quick-run-result");
  box.classList.remove("hidden");
  box.textContent = dryRun ? "Simulando plano em modo sombra..." : "Executando objetivo com agentes...";
  try {
    const res = await api("/api/runs", { method: "POST", body: JSON.stringify({ objetivo: obj, dry_run: dryRun }) });
    box.textContent = dryRun ? JSON.stringify(res.simulacao, null, 2) : `Concluído (${res.run_id}):\n${res.final}`;
    toast(dryRun ? "Simulação concluída." : `Execução ${res.run_id} concluída.`);
    await refresh();
  } catch (err) {
    box.textContent = `Erro: ${err.message}`;
  }
}
document.getElementById("btn-dry-run").onclick = () => triggerQuickRun(true);
document.getElementById("btn-run").onclick = () => triggerQuickRun(false);

document.getElementById("btn-cfg-preview").onclick = async () => {
  const res = await api("/api/config/preview", { method: "POST", body: JSON.stringify({ strategy: document.getElementById("cfg-strategy").value }) });
  const pre = document.getElementById("cfg-preview-out");
  pre.classList.remove("hidden");
  pre.textContent = JSON.stringify(res, null, 2);
};
document.getElementById("btn-cfg-save").onclick = async () => {
  await api("/api/config", {
    method: "POST",
    body: JSON.stringify({
      strategy: document.getElementById("cfg-strategy").value,
      approve_mode: document.getElementById("cfg-approve").value,
      allow_quality_degradation: document.getElementById("cfg-degrade").checked,
    }),
  });
  await refresh();
  toast("Configuração salva.");
};

function connectSSE() {
  const es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
  const pill = document.getElementById("live-pill");
  es.onopen = () => { pill.innerHTML = '<span class="dot"></span>SSE Conectado'; pill.className = "pill ok"; setStale(false); };
  es.onerror = () => { pill.innerHTML = '<span class="dot"></span>Desconectado'; pill.className = "pill err"; setStale(true); };
  es.onmessage = (msg) => {
    try {
      const ev = JSON.parse(msg.data);
      if (ev.type === "token_delta") {
        const box = document.getElementById("live-stream");
        if (box) {
          if (box.textContent.startsWith("(aguardando")) box.textContent = "";
          box.textContent += ev.delta;
          box.scrollTop = box.scrollHeight;
        }
        return;
      }
      if (ev.type && ev.type !== "connected") {
        EVENTS.push(ev);
        refresh();
      }
    } catch (_) {}
  };
}

refresh();
connectSSE();
