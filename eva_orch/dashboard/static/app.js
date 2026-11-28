const TOKEN = window.__EVA_ORCH_TOKEN__ || "";
let STATE = null;
let EVENTS = [];

const STATE_EMOJI = { saudavel: "🟢", degradado: "🟡", limitado: "🟠", indisponivel: "🔴", pausado: "⚪" };
const STATE_CLASS = { saudavel: "ok", degradado: "warn", limitado: "limit", indisponivel: "err", pausado: "pause" };
const PROV_COLORS = ["#38bdf8", "#a78bfa", "#34d399", "#fbbf24", "#f87171", "#f472b6"];

function esc(str) {
  return String(str ?? "").replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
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

function renderOverview() {
  if (!STATE) return;
  document.getElementById("strategy-pill").textContent = `estratégia: ${STATE.strategy}`;
  document.getElementById("cfg-strategy").value = STATE.strategy;
  document.getElementById("cfg-approve").value = STATE.policies.approve_mode;
  document.getElementById("cfg-degrade").checked = !!STATE.scheduler_config.allow_quality_degradation;

  const grid = document.getElementById("providers-grid");
  grid.innerHTML = "";
  for (const p of STATE.providers) {
    const emoji = STATE_EMOJI[p.state] || "⚪";
    const cls = STATE_CLASS[p.state] || "pause";
    const windowsHtml = (p.windows || []).map(w => {
      const reservePos = Math.max(0, 100 - (w.safety_reserve_pct || 0));
      const lim = w.limit_tokens != null ? `${w.used_tokens.toLocaleString()} / ${w.limit_tokens.toLocaleString()} tok` : `${w.used_tokens.toLocaleString()} tok (sem limite)`;
      return `
        <div style="margin-top:.55rem;">
          <div style="display:flex;justify-content:space-between;font-size:.82rem;">
            <span><strong>${w.window_name}</strong> (${w.period})<span class="badge-conf">${w.confidence}</span></span>
            <span>${w.used_pct}% • renova em ${fmtSeconds(w.seconds_to_reset)}</span>
          </div>
          <div class="bar-wrap">
            <div class="bar-fill" style="width:${Math.min(100, w.used_pct)}%"></div>
            ${w.limit_tokens != null ? `<div class="bar-reserve" style="left:${reservePos}%" title="Reserva de segurança (${w.safety_reserve_pct}%)"></div>` : ""}
          </div>
          <div class="muted">${lim} — ${w.projection}</div>
        </div>`;
    }).join("");

    const rl = p.rate_limit ? `RPM: ${p.rate_limit.remaining_requests ?? "?"}/${p.rate_limit.limit_requests ?? "?"} | TPM: ${p.rate_limit.remaining_tokens ?? "?"}` : "RPM/TPM: aguardando headers";
    const card = document.createElement("div");
    card.className = "card";
    const privLabel = p.trains_on_user_data ? `treina: ${esc(p.treina_com_seus_dados)}` : "privado (não treina)";
    card.innerHTML = `
      <div class="card-head">
        <div><strong>${esc(p.name)}</strong> <span class="muted">(${esc(p.type)})</span> <span class="pill">${esc(p.camada)}</span></div>
        <span class="pill ${cls}">${emoji} ${esc(p.state)}</span>
      </div>
      <div class="muted">${esc(p.reason)} • Privacidade: <strong>${privLabel}</strong> • Modelos: ${esc(p.models.join(", "))}</div>
      ${windowsHtml}
      <div class="meta">
        <span>CB: ${p.circuit_breaker}</span>
        <span>Latência: ${p.stats.avg_latency_ms}ms</span>
        <span>Erros: ${(p.stats.error_rate * 100).toFixed(1)}%</span>
        <span>Custo: $${p.stats.cost_usd.toFixed(5)} <span class="badge-conf">estimado</span></span>
      </div>
      <div class="muted" style="margin-top:.3rem;">${rl}</div>
      <div class="btn-row">
        <button class="btn sm" onclick="togglePause('${p.name}', ${p.paused})">${p.paused ? "Retomar" : "Pausar"}</button>
        <button class="btn sm" onclick="forceProvider('${p.forced ? "none" : p.name}')">${p.forced ? "Desforçar" : "Forçar"}</button>
        <button class="btn sm" onclick="editQuota('${p.name}')">Editar Cota</button>
        <button class="btn sm" onclick="testProvider('${p.name}')">Testar Conexão</button>
      </div>`;
    grid.appendChild(card);
  }
}

function renderAgentsAndDecisions() {
  if (!STATE) return;
  const active = document.getElementById("active-tasks");
  active.innerHTML = STATE.active_tasks.length
    ? STATE.active_tasks.map(t => `<div class="list-item">⚡ <strong>${t.agent}</strong> executando <code>${t.step_id}</code>: ${t.task}</div>`).join("")
    : `<div class="muted">Nenhum agente em execução neste momento.</div>`;

  document.getElementById("agents-list").innerHTML = STATE.agents.map(a => `
    <div class="card">
      <div class="card-head"><strong>${a.name}</strong><span class="pill">Tier ≥ ${a.min_tier}</span></div>
      <div class="muted">${a.description}</div>
      <div class="meta"><span>Sensibilidade: ${a.data_sensitivity}</span><span>Tools: ${a.tools.join(", ") || "-"}</span>${a.reviewed_by ? `<span>Revisor: ${a.reviewed_by}</span>` : ""}</div>
    </div>`).join("");

  document.getElementById("decisions-list").innerHTML = (STATE.recent_decisions || []).slice().reverse().map((d, i) => `
    <div class="list-item">
      <div style="cursor:pointer" onclick="document.getElementById('dec-${i}').classList.toggle('hidden')">
        <strong>${d.agent_name || "sistema"}</strong> → <code>${d.chosen_provider}/${d.chosen_model}</code>
        <span class="muted">(${d.strategy}) — ${d.reason}</span>
      </div>
      <pre id="dec-${i}" class="code hidden">${JSON.stringify(d.candidates, null, 2)}</pre>
    </div>`).join("") || `<div class="muted">Nenhuma decisão registrada ainda.</div>`;
}

function renderTimeline() {
  if (!STATE) return;
  const zoom = Number(document.getElementById("timeline-zoom").value || 2);
  const bar = document.getElementById("timeline-bar");
  const tl = STATE.timeline || [];
  bar.innerHTML = tl.length
    ? tl.map(ev => `<div class="tl-seg" style="background:${providerColor(ev.provider)};min-width:${zoom * 36}px" title="${ev.timestamp} • ${ev.detail}">${ev.provider} (${ev.kind})</div>`).join("")
    : `<div class="muted">Sem eventos de rodízio ainda.</div>`;
  document.getElementById("timeline-log").innerHTML = tl.slice().reverse().slice(0, 30).map(ev =>
    `<div class="list-item"><code>${ev.timestamp}</code> <strong>${ev.provider}</strong> [${ev.kind}] — ${ev.detail}</div>`
  ).join("");
}

function renderRuns() {
  if (!STATE) return;
  document.getElementById("runs-list").innerHTML = (STATE.runs || []).map(r => `
    <div class="list-item" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:.5rem;">
      <div><strong>${r.run_id}</strong> <span class="pill">${r.status}</span> — ${r.objetivo}</div>
      <div class="btn-row" style="margin:0;">
        <button class="btn sm" onclick="openRun('${r.run_id}')">Ver DAG</button>
        <a class="btn sm" href="/api/runs/${r.run_id}/report?fmt=md&token=${encodeURIComponent(TOKEN)}" target="_blank">Exportar MD</a>
        <a class="btn sm" href="/api/runs/${r.run_id}/report?fmt=html&token=${encodeURIComponent(TOKEN)}" target="_blank">Exportar HTML</a>
      </div>
    </div>`).join("") || `<div class="muted">Nenhuma execução registrada.</div>`;
}

async function openRun(runId) {
  const r = await api(`/api/runs/${runId}`);
  const box = document.getElementById("run-detail");
  box.classList.remove("hidden");
  const nodes = (r.plano || []).map(s => {
    const cp = (r.checkpoints || {})[s.id];
    const prov = (r.providers_used || {})[s.id] || "-";
    return `<div class="dag-node"><strong>${s.id}</strong> (${s.agent})<br/><span class="muted">deps: ${(s.depends_on || []).join(",") || "-"} | ${prov} | ${cp ? cp.status : "pendente"}</span></div>`;
  }).join(" ➜ ");
  box.innerHTML = `
    <h3>Execução ${r.run_id} (${r.status})</h3>
    <div>${nodes}</div>
    <div class="btn-row">
      <button class="btn sm" onclick="resumeRun('${r.run_id}')">Retomar</button>
      <button class="btn sm" onclick="cancelRun('${r.run_id}')">Cancelar</button>
    </div>
    <h4>Resultado Final</h4>
    <pre class="code">${(r.final || "(em andamento)").replace(/</g, "&lt;")}</pre>`;
}

function renderCosts() {
  if (!STATE) return;
  const renderBars = (targetId, data) => {
    const entries = Object.entries(data || {});
    const maxTok = Math.max(1, ...entries.map(([, v]) => v.tokens || 0));
    document.getElementById(targetId).innerHTML = entries.length ? entries.map(([k, v]) => `
      <div style="margin-bottom:.6rem;">
        <div style="display:flex;justify-content:space-between;font-size:.85rem;">
          <strong>${k}</strong><span>${Math.round(v.tokens).toLocaleString()} tok • $${v.cost_usd.toFixed(5)} (${Math.round(v.calls)} chamadas)</span>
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
    `<div class="list-item">⚠️ <strong>${a.provider}</strong> (${a.threshold_pct}%): ${a.message}</div>`
  ).join("") || `<div class="muted">Nenhum alerta emitido.</div>`;

  const q = (document.getElementById("log-filter").value || "").toLowerCase();
  const filtered = EVENTS.filter(e => !q || JSON.stringify(e).toLowerCase().includes(q));
  document.getElementById("events-list").innerHTML = filtered.slice().reverse().slice(0, 60).map(e =>
    `<div class="list-item"><code>${e.timestamp || ""}</code> <strong>${e.type}</strong> <span class="muted">${JSON.stringify(e)}</span></div>`
  ).join("") || `<div class="muted">Sem eventos no log.</div>`;
}

function renderFreeMode() {
  if (!STATE || !STATE.free_quota) return;
  const fq = STATE.free_quota;
  const fm = STATE.free_mode || {};
  document.getElementById("free-summary").innerHTML = `
    <div class="card">
      <div class="card-head"><strong>Cota Gratuita Aproveitada Hoje</strong><span class="badge-conf">${esc(fq.confidence)}</span></div>
      <div style="font-size:1.6rem;font-weight:700;">${fq.daily_utilization_pct}%</div>
      <div class="muted">Restante hoje: ${fq.daily_remaining_tokens.toLocaleString()} / ${fq.daily_limit_tokens.toLocaleString()} tokens</div>
    </div>
    <div class="card">
      <div class="card-head"><strong>Ao Esgotar Tudo</strong><span class="pill">${esc(fm.on_exhausted || "esperar-renovacao")}</span></div>
      <div class="muted">Próxima renovação: ${esc(fq.next_reset_at || "indefinida")} • Fallback local: ${fm.use_local_fallback ? "ativo" : "desligado"} • Pago confirmado: ${fm.paid_confirmed ? "sim" : "não"}</div>
    </div>`;
  const chain = fm.fallback_chain || [];
  document.getElementById("free-chain").innerHTML = chain.length
    ? chain.map((name, i) => `<div class="list-item"><strong>#${i + 1}</strong> ${esc(name)}</div>`).join("")
    : `<div class="muted">Nenhuma cadeia de fallback configurada.</div>`;
}

async function renderCalibration() {
  try {
    const cal = await api("/api/calibration");
    document.getElementById("cal-leaderboard").innerHTML = (cal.leaderboard || []).length
      ? cal.leaderboard.map(x => `
        <div class="list-item">
          <strong>${esc(x.provider)}/${esc(x.model)}</strong> (${esc(x.agent)})
          <span class="pill ${x.drift_detected ? "err" : "ok"}">score=${x.empirical_score}</span>
          <div class="muted">Amostras: ${x.samples} • 1ª passada: ${(x.first_pass_rate * 100).toFixed(0)}% • Nota: ${x.avg_review_score}/10 • Retrabalho: ${x.rework_multiplier}x${x.drift_detail ? ` • DRIFT: ${esc(x.drift_detail)}` : ""}</div>
        </div>`).join("")
      : `<div class="muted">Sem observações de calibração ainda. Execute tarefas para calibrar automaticamente.</div>`;
    document.getElementById("cal-recs").innerHTML = (cal.recommendations || []).length
      ? cal.recommendations.map(r => `
        <div class="list-item">
          <strong>${esc(r.verdict)}</strong> — ${esc(r.agent)}: <code>${esc(r.candidate_provider)}/${esc(r.candidate_model)}</code> vs <code>${esc(r.primary_provider)}/${esc(r.primary_model)}</code>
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
  await api(`/api/providers/${name}/${paused ? "resume" : "pause"}`, { method: "POST" });
  await refresh();
}
async function forceProvider(name) {
  await api(`/api/providers/${name}/force`, { method: "POST" });
  await refresh();
}
async function editQuota(name) {
  const val = prompt(`Novo limite de tokens para '${name}' (janela principal):`, "500000");
  if (!val) return;
  const prov = STATE.providers.find(p => p.name === name);
  const wname = (prov && prov.windows[0]) ? prov.windows[0].window_name : "diaria";
  await api(`/api/providers/${name}/quota`, { method: "POST", body: JSON.stringify({ window_name: wname, token_limit: Number(val) }) });
  await refresh();
}
async function testProvider(name) {
  const res = await api(`/api/providers/${name}/test`, { method: "POST" });
  alert(`Teste ${name}: ${res.ok ? "OK" : "FALHA"} — ${res.message} (${res.latency_ms.toFixed(1)}ms)`);
}
async function resumeRun(id) { await api(`/api/runs/${id}/resume`, { method: "POST" }); await refresh(); }
async function cancelRun(id) { await api(`/api/runs/${id}/cancel`, { method: "POST" }); await refresh(); }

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
document.getElementById("btn-refresh").onclick = refresh;
document.getElementById("timeline-zoom").oninput = renderTimeline;
document.getElementById("log-filter").oninput = renderAlertsAndEvents;

async function triggerQuickRun(dryRun) {
  const obj = document.getElementById("quick-objective").value.trim();
  if (!obj) return;
  const box = document.getElementById("quick-run-result");
  box.classList.remove("hidden");
  box.textContent = dryRun ? "Simulando plano..." : "Executando objetivo...";
  try {
    const res = await api("/api/runs", { method: "POST", body: JSON.stringify({ objetivo: obj, dry_run: dryRun }) });
    box.textContent = dryRun ? JSON.stringify(res.simulacao, null, 2) : `Concluído (${res.run_id}):\n${res.final}`;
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
  alert("Configuração atualizada.");
};

function connectSSE() {
  const es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
  const pill = document.getElementById("live-pill");
  es.onopen = () => { pill.textContent = "SSE Conectado"; pill.className = "pill ok"; setStale(false); };
  es.onerror = () => { pill.textContent = "Desconectado (dados desatualizados)"; pill.className = "pill err"; setStale(true); };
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
