import { playAlertTone } from "./audio_alert.js";
import { renderNetLiveCanvas, renderStepsChart } from "./charts.js";

const PHASE_LABELS = {
  IDLE_COOLING: "Đang nghỉ · giữ ấm Cache",
  TOOL_LOCAL: "Đang chạy tool",
  UPLOAD_WAIT_TTFB: "Đang gửi · chờ phản hồi",
  TPU_THINKING_STREAM: "Đang suy luận & trả lời",
  DISPATCH_COMMIT: "Đã chốt bước",
};

const MISS_LABELS = {
  TTL_TIMEOUT: "Hết TTL 5p",
  MODEL_CHANGE: "Đổi Model",
  SOCKET_ENDPOINT_SWITCH: "Đổi IP / Rớt Socket",
  CONTEXT_TRUNCATION_OR_RESET: "Nén / Sửa Prefix",
  UNKNOWN_OR_ENDPOINT_SWITCH: "Rớt Cache",
};

const TAG_OPTIONS = ["", "Đang làm", "Chờ duyệt", "Đang test", "Xong"];

let latestState = null;
let chartMode = "tokens";
let stepFilter = "all";
let sessionListFilter = "all";
let sessionSearchQuery = "";
let lastAlertId = "";
let lastSessionsTableSig = "";
const selectedForDelete = new Set();
let pendingDeleteRequest = null;
let hudStoppedByUser = false;
let activeWs = null;
let wsReconnectTimer = null;
let filterFormHydrated = false;
let lastSandboxMaskedText = "";

const el = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtTok(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}k`;
  return String(Math.round(v));
}

function fmtMMSS(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function fmtClock(ts) {
  if (!ts) return "--:--:--";
  return new Date(ts * 1000).toTimeString().slice(0, 8);
}

function fmtAge(ts, nowTs) {
  if (!ts) return "--";
  const diff = Math.max(0, Math.floor((nowTs || Date.now() / 1000) - ts));
  if (diff < 60) return `${diff}s trước`;
  if (diff < 3600) return `${Math.floor(diff / 60)}p trước`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}g trước`;
  return `${Math.floor(diff / 86400)} ngày trước`;
}

function fmtAction(act) {
  if (!act) return "";
  return act.target ? `${act.verb}: ${act.target}` : act.verb;
}

async function postJson(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

function switchTab(target) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-tab") === target);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${target}`);
  });
  if (target === "projects" && latestState) {
    renderProjectsTab(latestState, true);
    loadMissReasons();
  }
  if (target === "agent" && latestState) {
    renderAgentTab(latestState, true);
  }
}

function renderPhaseBanner(state) {
  const fsm = state.fsm || {};
  const net = state.network || {};
  const guard = state.guardian || {};
  const scope = state.scope_summary || {};
  const diag = guard.network_diagnosis || {};
  const banner = el("phaseBanner");

  banner.classList.remove("alert-red", "alert-yellow");
  const phase = fsm.phase || "IDLE_COOLING";

  const minTtl = state.settings?.view_scope === "session"
    ? Number(fsm.ttl_remaining_s || 0)
    : Number(scope.min_ttl_remaining_s || 0);
  const hasWarmRisk = minTtl > 0 && minTtl <= 60 && (scope.total_context_warm || state.active_session?.current_context || 0) > 0;

  if (fsm.is_slow_tpu || diag.status === "NETWORK_STALL_SUSPECTED") {
    banner.classList.add("alert-red");
    el("phaseTitle").textContent =
      diag.status === "NETWORK_STALL_SUSPECTED"
        ? "Nghi nghẽn TCP cục bộ khi chờ TPU"
        : `Phản hồi lâu (>90s) · đã chờ ${fsm.total_tpu_wait_s}s`;
    el("phaseSub").textContent = diag.detail || "Chưa ghi xong bước mới vào transcript.jsonl";
  } else if (guard.guard_active && hasWarmRisk) {
    banner.classList.add("alert-yellow");
    const who = scope.min_ttl_session_title ? ` (${scope.min_ttl_session_title})` : "";
    el("phaseTitle").textContent = `Sắp rớt Cache${who} · còn ${fmtMMSS(minTtl)}`;
    el("phaseSub").textContent = `${scope.running_count || 0} phiên đang chạy · ${scope.warm_count || 0} phiên giữ Cache ấm`;
  } else if (guard.guard_active && state.settings?.view_scope === "session" && fsm.ttl_remaining_s <= 0 && (state.active_session?.current_context || 0) > 0) {
    banner.classList.add("alert-red");
    el("phaseTitle").textContent = `Cache ${fmtTok(state.active_session.current_context)} đã hết TTL 5 phút`;
    el("phaseSub").textContent = "Gửi tiếp sẽ nạp lại Fresh Input. Nên dùng Copy Handoff.";
  } else {
    const parallelPrefix =
      (scope.running_count || 0) > 1
        ? `${scope.running_count} phiên đang chạy song song`
        : PHASE_LABELS[phase] || phase;
    el("phaseTitle").textContent = parallelPrefix;
    const toolsTxt = (fsm.active_tools || []).length ? `Tool: ${fsm.active_tools.join(", ")}` : "";
    const warmTxt = (scope.warm_count || 0) > 0 ? `${scope.warm_count} cache ấm` : "";
    const ackTxt = phase === "UPLOAD_WAIT_TTFB" ? (fsm.ack_confirmed ? "đã nhận ACK" : "đang gửi") : "";
    el("phaseSub").textContent = [toolsTxt, ackTxt, warmTxt].filter(Boolean).join(" · ");
  }

  el("phaseTimer").textContent = `${Number(fsm.phase_elapsed_s || 0).toFixed(1)}s`;
  el("phaseNetHint").textContent = net.active_remote_ip
    ? `${net.active_remote_ip}:443 · ${net.in_kbps || 0} KB/s`
    : "Chờ socket :443";

  document.querySelectorAll(".pipe-step").forEach((node) => {
    const p = node.getAttribute("data-phase");
    const active = p === phase || (p === "DISPATCH_COMMIT" && fsm.dispatch_active);
    node.classList.toggle("active", active);
  });

  el("pipeToolTime").textContent = fsm.tool_elapsed_s > 0 ? `${fsm.tool_elapsed_s}s` : "--";
  el("pipeTtfbTime").textContent = fsm.ttfb_elapsed_s > 0 ? `${fsm.ttfb_elapsed_s}s` : "--";
  el("pipeThinkTime").textContent = fsm.thinking_elapsed_s > 0 ? `${fsm.thinking_elapsed_s}s` : "--";
  const lastStep = (state.steps || []).slice(-1)[0];
  el("pipeOutInfo").textContent = lastStep ? `${fmtTok(lastStep.output_tokens)}` : "--";
}

function renderParallelDock(state) {
  const dock = el("parallelDock");
  const live = state.live_sessions || [];
  const activeSid = state.active_session?.session_id || "";
  const runningCount = live.filter((s) => s.is_running).length;
  const warmCount = live.filter((s) => (s.ttl_remaining_s || 0) > 0).length;

  el("dockSummaryText").textContent = `${live.length} phiên gần đây · ${runningCount} đang chạy · ${warmCount} cache ấm`;

  if (!live.length) {
    dock.innerHTML = `<div class="text-muted">Chưa ghi nhận phiên nào.</div>`;
    return;
  }

  dock.innerHTML = live
    .map((s) => {
      const ttl = Number(s.ttl_remaining_s || 0);
      const isRun = Boolean(s.is_running);
      const isSelected = s.session_id === activeSid && state.settings?.view_scope === "session";
      const isUrgent = ttl > 0 && ttl <= 60;
      const dotCls = isRun ? "dot-run" : isUrgent ? "dot-warn" : ttl > 0 ? "dot-warm" : "dot-idle";
      const ttlLabel = isRun
        ? `${PHASE_LABELS[s.phase] === "Đang chạy tool" ? "Tool" : "Đang chạy"} ${Number(s.phase_elapsed_s || 0).toFixed(0)}s`
        : ttl > 0
        ? `TTL ${fmtMMSS(ttl)}`
        : fmtAge(s.file_mtime, state.server_ts);
      const ttlCls = isRun ? "text-green" : isUrgent ? "text-yellow" : ttl > 0 ? "text-cyan" : "text-muted";
      const lastAct = (s.recent_actions || []).slice(-1)[0];
      const workLine = lastAct
        ? fmtAction(lastAct)
        : s.last_user_prompt || s.first_user_prompt || "Chưa có thao tác gần đây";
      const subBadge = s.subagent_count > 0 ? ` · +${s.subagent_count} tác tử` : "";
      const cardCls = `dock-card${isSelected ? " selected" : ""}${isUrgent ? " urgent" : ""}`;
      const showHandoff = ttl <= 90 && (s.current_context || 0) >= 20000;

      return `
        <div class="${cardCls}" data-dock-sid="${escapeHtml(s.session_id)}">
          <div class="dock-row-top">
            <div class="dock-title-wrap">
              <span class="dock-dot ${dotCls}"></span>
              <span class="dock-title" title="${escapeHtml(s.title)}">${escapeHtml(s.title)}</span>
            </div>
            <span class="dock-ttl ${ttlCls}">${escapeHtml(ttlLabel)}</span>
          </div>
          <div class="dock-meta">
            <span>${escapeHtml(s.project_name || "Chưa gắn dự án")}${subBadge}</span>
            <span>Ctx ${fmtTok(s.current_context)} · ${s.cache_pct}%</span>
          </div>
          <div class="dock-work" title="${escapeHtml(workLine)}">${escapeHtml(workLine)}</div>
          <div class="dock-foot">
            <span class="text-muted">Fresh <strong class="text-red">${fmtTok(s.rollup_fresh_input ?? s.total_fresh_input)}</strong> · Cache <strong class="text-green">${fmtTok(s.rollup_cache_read ?? s.total_cache_read)}</strong></span>
            ${showHandoff ? `<button class="btn-link text-yellow" data-dock-handoff="${escapeHtml(s.session_id)}" type="button">Handoff</button>` : ""}
          </div>
        </div>
      `;
    })
    .join("");
}

function renderWorkProgress(state) {
  const scope = state.settings?.view_scope || "parallel";
  const body = el("workProgressBody");
  const meta = el("workProgressMeta");

  if (scope === "parallel") {
    const projects = (state.projects || []).slice(0, 4);
    meta.textContent = `${(state.projects || []).length} dự án`;
    if (!projects.length) {
      body.innerHTML = `<div class="text-muted">Chưa có dữ liệu tiến độ.</div>`;
      return;
    }
    body.innerHTML = projects
      .map((p) => {
        const chk = p.checklist_total > 0 ? ` · Checklist ${p.checklist_done}/${p.checklist_total}` : "";
        const act = p.latest_action ? fmtAction(p.latest_action) : "Chưa có thao tác";
        return `
          <div class="work-col">
            <div class="work-col-label">${escapeHtml(p.project_name)} · ${p.running_count} chạy / ${p.session_count} phiên${chk}</div>
            <div><strong>${escapeHtml(p.latest_prompt || "Chưa có mô tả yêu cầu")}</strong></div>
            <div class="text-muted" style="margin-top:4px">${escapeHtml(act)}</div>
          </div>
        `;
      })
      .join("");
    return;
  }

  const sess = state.active_session;
  if (!sess) {
    meta.textContent = "--";
    body.innerHTML = `<div class="text-muted">Chưa chọn phiên.</div>`;
    return;
  }

  const chkLabel = sess.checklist_total > 0
    ? `Checklist ${sess.checklist_done}/${sess.checklist_total} (${sess.checklist_source})`
    : `${sess.project_name}`;
  meta.textContent = chkLabel;

  const actions = (sess.recent_actions || []).slice(-4).reverse();
  const files = (sess.recent_files || []).slice(-4).reverse();
  body.innerHTML = `
    <div class="work-col">
      <div class="work-col-label">Mục tiêu &amp; Yêu cầu gần nhất</div>
      <div>${escapeHtml(sess.first_user_prompt || "Chưa có")}</div>
      ${sess.last_user_prompt && sess.last_user_prompt !== sess.first_user_prompt ? `<div class="text-muted" style="margin-top:4px">Gần nhất: ${escapeHtml(sess.last_user_prompt)}</div>` : ""}
    </div>
    <div class="work-col">
      <div class="work-col-label">Thao tác gần nhất</div>
      ${actions.length ? `<ul class="work-list">${actions.map((a) => `<li>#${a.step_index} ${escapeHtml(fmtAction(a))}</li>`).join("")}</ul>` : `<div class="text-muted">Chưa có thao tác công cụ</div>`}
    </div>
    <div class="work-col">
      <div class="work-col-label">Tệp vừa chạm tới</div>
      ${files.length ? `<ul class="work-list">${files.map((f) => `<li title="${escapeHtml(f)}">${escapeHtml(f.split(/[\\/]/).pop() || f)}</li>`).join("")}</ul>` : `<div class="text-muted">Chưa ghi nhận tệp</div>`}
    </div>
  `;
}

function renderOverview(state) {
  const sav = state.savings || {};
  el("savingsSincePill").textContent = sav.hud_started_ts ? `Mở lúc ${fmtClock(sav.hud_started_ts)}` : "--:--:--";
  el("runSavedBig").textContent = `+${fmtTok(sav.run_total_saved_tokens || 0)}`;
  el("lifetimeSavedText").textContent = fmtTok(sav.lifetime_saved_tokens || 0);
  el("savedLiveCache").textContent = fmtTok(sav.run_live_cache_tokens || 0);
  el("savedGuardRescue").textContent = fmtTok(sav.run_guard_rescued_tokens || 0);
  el("savedHandoffCut").textContent = fmtTok(sav.run_handoff_rescued_tokens || 0);

  const scope = state.scope_summary || {};
  const sess = state.active_session;
  const fsm = state.fsm || {};
  const lat = state.latency_profile || {};
  const steps = state.steps || [];
  const isSingle = state.settings?.view_scope === "session";

  const dataSrc = isSingle && !state.settings?.include_subagents && sess ? sess : scope;
  el("ratioCardTitle").textContent = `Cache Read / Fresh Input · ${scope.scope_label || "Đa phiên"}`;
  el("modelPill").textContent = isSingle
    ? sess?.current_model || "--"
    : (scope.models || []).join(", ") || "--";

  el("cachePctBig").textContent = `${dataSrc.cache_pct ?? 0}%`;
  el("freshPctBig").textContent = `${dataSrc.fresh_pct ?? 0}%`;
  el("cacheRatioBar").style.width = `${dataSrc.cache_pct ?? 0}%`;
  el("llmStepsCount").textContent = String(dataSrc.llm_steps ?? 0);
  el("scopeCountMeta").textContent = `${scope.session_count || 0} phiên${scope.subagent_count ? ` (${scope.subagent_count} tác tử)` : ""}`;
  el("totalCacheTok").textContent = fmtTok(dataSrc.total_cache_read);
  el("totalFreshTok").textContent = fmtTok(dataSrc.total_fresh_input);
  el("totalOutTok").textContent = fmtTok(dataSrc.total_output);

  const last = steps[steps.length - 1];
  el("lastStepRatio").textContent = last
    ? `${(last.cache_ratio * 100).toFixed(1)}% / ${(last.fresh_ratio * 100).toFixed(1)}%`
    : "-- / --";

  // TTL Card: in parallel/workspace mode, show soonest-expiring warm session
  const ttl = isSingle ? Number(fsm.ttl_remaining_s || 0) : Number(scope.min_ttl_remaining_s || 0);
  el("ttlCardTitle").textContent = isSingle ? "Tuổi thọ Cache (TTL 5p)" : "TTL sớm hết hạn nhất (Đa phiên)";
  el("ttlClock").textContent = fmtMMSS(ttl);
  const ttlPct = Math.min(100, Math.max(0, (ttl / 300.0) * 100));
  const ttlBar = el("ttlBar");
  ttlBar.style.width = `${ttlPct}%`;
  ttlBar.className = ttl <= 0 ? "progress-fill-red" : ttl <= 60 ? "progress-fill-red" : ttl <= 180 ? "progress-fill-yellow" : "progress-fill-green";

  const tempLabel = ttl <= 0 ? "Hết hạn (00:00)" : ttl <= 60 ? "Sắp rớt" : ttl <= 180 ? "Đang nguội" : "Đang ấm";
  el("ttlTempBadge").textContent = tempLabel;
  el("curContextTok").textContent = fmtTok(isSingle ? sess?.current_context : scope.total_context_warm || sess?.current_context);
  el("missCountText").textContent = `${dataSrc.cache_miss_count ?? 0} lần`;

  const lastMiss = [...steps].reverse().find((s) => s.is_cache_miss);
  el("lastMissReasonBadge").textContent = lastMiss
    ? `Gần nhất: ${MISS_LABELS[lastMiss.miss_reason] || lastMiss.miss_reason}`
    : "";

  const urgentRow = el("ttlUrgentRow");
  if (!isSingle && scope.min_ttl_session_id && ttl > 0) {
    urgentRow.classList.remove("hidden");
    el("ttlUrgentLabel").textContent = `${scope.min_ttl_project_name} · ${scope.min_ttl_session_title}`;
    el("btnJumpUrgent").dataset.sid = scope.min_ttl_session_id;
    el("btnHandoffUrgent").dataset.sid = scope.min_ttl_session_id;
  } else {
    urgentRow.classList.add("hidden");
  }

  renderWorkProgress(state);

  // Latency Breakdown
  el("tokPerSecBadge").textContent = `${lat.last_tok_per_s || 0} tok/s`;
  el("latLast").textContent = `${lat.last_step_s || 0}s`;
  el("latP50").textContent = `${lat.p50_s || 0}s`;
  el("latP95").textContent = `${lat.p95_s || 0}s`;
  el("latAvgTtfb").textContent = `${lat.avg_ttfb_s || 0}s`;

  const bd = lat.last_breakdown || {};
  const bdTotal = Math.max(0.01, bd.total_s || 0.01);
  el("breakdownTotal").textContent = `${bd.total_s || 0}s`;
  el("segTtfb").style.width = `${((bd.ttfb_s || 0) / bdTotal) * 100}%`;
  el("segGen").style.width = `${((bd.thinking_gen_s || 0) / bdTotal) * 100}%`;
  el("segMon").style.width = `${((bd.monitor_s || 0) / bdTotal) * 100}%`;
  el("segTool").style.width = `${((bd.tool_local_s || 0) / bdTotal) * 100}%`;
  el("hitVsMissCompare").textContent = `HIT TB ${lat.hit_avg_s || 0}s (${lat.hit_count || 0}) · MISS TB ${lat.miss_avg_s || 0}s (${lat.miss_count || 0})`;

  // 40 Steps Chart
  const slice = steps.slice(-40);
  const sumCache = slice.reduce((a, b) => a + (b.cache_read_tokens || 0), 0);
  const sumFresh = slice.reduce((a, b) => a + (b.input_tokens || 0), 0);
  el("chartTotalPrompt").textContent = `${slice.length} bước gần nhất (${fmtTok(sumCache + sumFresh)} prompt)`;
  el("chartCacheSum").textContent = fmtTok(sumCache);
  el("chartFreshSum").textContent = fmtTok(sumFresh);
  el("chartWindowSpan").textContent =
    slice.length >= 2
      ? `${fmtClock(slice[0].timestamp)} - ${fmtClock(slice[slice.length - 1].timestamp)}`
      : "--";

  renderStepsChart(el("stepsChartSvg"), el("chartTooltip"), steps, chartMode, escapeHtml);

  if (last) {
    const sessTag = last.session_title ? ` · ${escapeHtml(last.session_title)}` : "";
    el("latestStepSummary").innerHTML =
      `Bước mới nhất <strong>#${last.step_index}</strong> (${fmtClock(last.timestamp)}${sessTag}) · ` +
      `<span class="text-green">Cache ${(last.cache_ratio * 100).toFixed(1)}% (${fmtTok(last.cache_read_tokens)})</span> · ` +
      `<span class="text-red">Fresh ${(last.fresh_ratio * 100).toFixed(1)}% (${fmtTok(last.input_tokens)})</span> · ` +
      `Out ${fmtTok(last.output_tokens)} · ${last.total_latency_s}s`;
  }
}

async function loadMissReasons() {
  try {
    const data = await fetch("/api/sessions").then((r) => r.json());
    const reasons = data.miss_reasons_summary || {};
    const entries = Object.entries(reasons);
    el("missReasonSummary").innerHTML = entries.length
      ? entries.map(([k, v]) => `<span>${escapeHtml(MISS_LABELS[k] || k)}: <strong>${v}</strong></span>`).join(" · ")
      : `<span>Chưa có lần rớt cache</span>`;
  } catch (_) {}
}

function updateBulkDeleteButton() {
  const btn = el("btnDeleteSelected");
  const n = selectedForDelete.size;
  btn.textContent = `Xóa đã chọn (${n})`;
  btn.classList.toggle("hidden", n === 0);
}

function renderProjectsTab(state, force = false) {
  const projects = state.projects || [];
  el("projectsCountLabel").textContent = `${projects.length} dự án`;

  const grid = el("projectsGrid");
  grid.innerHTML = projects.length
    ? projects
        .map((p) => {
          const chk = p.checklist_total > 0 ? `Checklist ${p.checklist_done}/${p.checklist_total}` : "";
          const act = p.latest_action ? fmtAction(p.latest_action) : "";
          const statusTxt = p.running_count > 0
            ? `<span class="text-green">${p.running_count} đang chạy</span>`
            : p.warm_count > 0
            ? `<span class="text-cyan">${p.warm_count} cache ấm</span>`
            : `<span class="text-muted">${fmtAge(p.latest_mtime, state.server_ts)}</span>`;
          return `
            <div class="project-card">
              <div class="project-card-head">
                <span class="project-name">${escapeHtml(p.project_name)}</span>
                <button class="btn-link" data-open-workspace="${escapeHtml(p.project_name)}" type="button">Xem dự án</button>
              </div>
              <div class="project-path" title="${escapeHtml(p.workspace_path || p.project_name)}">${escapeHtml(p.workspace_path || "Không có đường dẫn workspace")}</div>
              <div class="project-stats">
                <span>${statusTxt} · ${p.session_count} phiên</span>
                <span><strong class="text-green">${p.cache_pct}%</strong> · Fresh <strong class="text-red">${fmtTok(p.total_fresh_input)}</strong></span>
              </div>
              <div class="project-prompt" title="${escapeHtml(p.latest_prompt || act)}">${escapeHtml(p.latest_prompt || act || "Chưa có hoạt động gần đây")}</div>
              ${chk ? `<div class="meta-mono">${escapeHtml(chk)}</div>` : ""}
            </div>
          `;
        })
        .join("")
    : `<div class="text-muted">Chưa có dự án nào.</div>`;

  const hiddenCount = Number(state.hidden_count || 0);
  const btnRestore = el("btnRestoreHidden");
  btnRestore.textContent = `Khôi phục đã ẩn (${hiddenCount})`;
  btnRestore.classList.toggle("hidden", hiddenCount === 0);

  const sessions = state.sessions || [];
  const existingIds = new Set(sessions.map((s) => s.session_id));
  for (const sid of Array.from(selectedForDelete)) {
    if (!existingIds.has(sid)) selectedForDelete.delete(sid);
  }
  updateBulkDeleteButton();

  const q = sessionSearchQuery.trim().toLowerCase();
  const filtered = sessions.filter((s) => {
    if (sessionListFilter === "live" && !s.is_running && (s.ttl_remaining_s || 0) <= 0) return false;
    if (sessionListFilter === "idle" && (s.is_running || (s.ttl_remaining_s || 0) > 0)) return false;
    if (q) {
      const hay = `${s.title} ${s.project_name} ${s.last_user_prompt || ""} ${s.first_user_prompt || ""} ${s.tag || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const sig = `${sessionListFilter}|${q}|${filtered.map((s) => `${s.session_id}:${s.llm_steps}:${s.tag}:${s.is_running}:${Math.floor(s.ttl_remaining_s / 10)}`).join(",")}`;
  if (!force && sig === lastSessionsTableSig) return;
  lastSessionsTableSig = sig;

  const wrap = el("multiSessionTableWrap");
  if (!filtered.length) {
    wrap.innerHTML = `<div class="text-muted">Không có phiên nào khớp bộ lọc.</div>`;
    return;
  }

  wrap.innerHTML = `
    <table>
      <thead>
        <tr>
          <th style="width:28px"><input id="chkSelectAllIdle" type="checkbox" title="Chọn tất cả phiên đã nghỉ" /></th>
          <th>Phiên / Dự án</th>
          <th>Trạng thái</th>
          <th>Tiến độ</th>
          <th>Bước</th>
          <th>Cache / Fresh</th>
          <th>Rớt</th>
          <th>Cập nhật</th>
          <th>Thao tác</th>
        </tr>
      </thead>
      <tbody>
        ${filtered
          .map((s) => {
            const isSub = Boolean(s.parent_session_id);
            const checked = selectedForDelete.has(s.session_id) ? "checked" : "";
            const disabled = s.is_running ? "disabled" : "";
            const stateBadge = s.is_running
              ? `<span class="text-green">Đang chạy</span>`
              : (s.ttl_remaining_s || 0) > 0
              ? `<span class="text-cyan">TTL ${fmtMMSS(s.ttl_remaining_s)}</span>`
              : `<span class="text-muted">Đã nghỉ</span>`;
            const tagOpts = TAG_OPTIONS.map(
              (t) => `<option value="${escapeHtml(t)}"${(s.tag || "") === t ? " selected" : ""}>${t || "--"}</option>`
            ).join("");
            const subNote = s.subagent_count > 0 ? ` · +${s.subagent_count} tác tử` : isSub ? ` · subagent (${s.agent_name || "con"})` : "";
            return `
              <tr class="${isSub ? "row-subagent" : ""}" data-sid="${escapeHtml(s.session_id)}">
                <td><input type="checkbox" class="chk-del-row" data-sid="${escapeHtml(s.session_id)}" ${checked} ${disabled} /></td>
                <td>
                  <div><strong>${escapeHtml(s.title)}</strong></div>
                  <div class="text-muted" style="font-size:11px">${escapeHtml(s.project_name)}${escapeHtml(subNote)}</div>
                </td>
                <td>${stateBadge}</td>
                <td><select class="tag-select" data-tag-sid="${escapeHtml(s.session_id)}">${tagOpts}</select></td>
                <td>${s.llm_steps}</td>
                <td><span class="text-green">${fmtTok(s.total_cache_read)}</span> / <span class="text-red">${fmtTok(s.total_fresh_input)}</span></td>
                <td class="text-yellow">${s.cache_miss_count}</td>
                <td class="text-muted">${fmtAge(s.file_mtime, state.server_ts)}</td>
                <td>
                  <span class="row-actions">
                    <button class="btn-link" data-row-view="${escapeHtml(s.session_id)}" type="button">Xem</button>
                    <button class="btn-link" data-row-handoff="${escapeHtml(s.session_id)}" type="button">Handoff</button>
                    ${s.is_running ? "" : `<button class="btn-link text-red" data-row-delete="${escapeHtml(s.session_id)}" type="button">Xóa</button>`}
                  </span>
                </td>
              </tr>
            `;
          })
          .join("")}
      </tbody>
    </table>
  `;

  if (!el("handoffTextarea").value && sessions[0]) {
    loadHandoffPreview(sessions[0].session_id);
  }
}

async function loadHandoffPreview(sid) {
  if (!sid) return;
  try {
    const h = await fetch(`/api/handoff?session_id=${encodeURIComponent(sid)}`).then((r) => r.json());
    el("handoffTextarea").value = h.markdown || "";
    el("handoffTextarea").dataset.sid = sid;
  } catch (_) {}
}

function renderStepsTab(state) {
  const steps = [...(state.steps || [])].reverse();
  const filtered = steps.filter((s) => {
    if (stepFilter === "miss") return s.is_cache_miss;
    if (stepFilter === "bloat") return s.is_bloat;
    if (stepFilter === "slow") return s.total_latency_s >= 90.0;
    return true;
  });
  const showSessionCol = state.settings?.view_scope !== "session" || state.settings?.include_subagents;

  el("stepsTableWrap").innerHTML = filtered.length
    ? `<table><thead><tr><th>Bước</th><th>Giờ</th>${showSessionCol ? "<th>Phiên</th>" : ""}<th>Model</th><th>Cache Read</th><th>Fresh Input</th><th>Output</th><th>Độ trễ (Tool/TTFB/Gen)</th><th>Công cụ &amp; Nhãn</th></tr></thead><tbody>${filtered
        .map((s) => {
          const tags = [];
          if (s.is_cache_miss) tags.push(`<span class="text-yellow">${escapeHtml(MISS_LABELS[s.miss_reason] || "Rớt Cache")}</span>`);
          if (s.is_bloat) tags.push(`<span style="color:#f97316">+${fmtTok(s.delta_context)}</span>`);
          if (s.tool_calls && s.tool_calls.length) tags.push(escapeHtml(s.tool_calls.join(", ")));
          const sessTd = showSessionCol ? `<td class="text-muted">${escapeHtml(s.session_title || "--")}</td>` : "";
          return `<tr class="${s.is_cache_miss ? "row-miss" : ""}"><td>#${s.step_index}</td><td>${fmtClock(s.timestamp)}</td>${sessTd}<td>${escapeHtml(s.model)}</td><td class="text-green">${fmtTok(s.cache_read_tokens)}</td><td class="text-red">${fmtTok(s.input_tokens)}</td><td>${fmtTok(s.output_tokens)}</td><td>${s.total_latency_s}s (${s.tool_local_s}/${s.ttfb_s}/${s.thinking_gen_s})</td><td>${tags.join(" · ") || "--"}</td></tr>`;
        })
        .join("")}</tbody></table>`
    : `<div class="text-muted">Không có bước nào khớp bộ lọc.</div>`;
}

function renderNetworkTab(state) {
  const net = state.network || {};
  const ka = net.keepalive || {};
  const winKa = ka.windows || {};
  const wslKa = ka.wsl || {};
  const guard = state.guardian || {};
  const proc = state.process || {};

  el("kaStatusPill").textContent = winKa.is_optimized ? "Tối ưu 15s" : "Mặc định";
  el("kaWinLabel").textContent = winKa.label || "--";
  el("kaWslLabel").textContent = wslKa.label || "--";
  const diag = guard.network_diagnosis || {};
  el("netDiagText").textContent = diag.detail || "Ổn định";

  el("guardPanelPill").textContent = guard.guard_active
    ? `Đang canh (${guard.guarded_warm_count || 0} ấm)`
    : "Chờ ngưỡng";
  el("netTelemetrySummary").textContent = `${net.telemetry_mode || "--"} · RTT ${net.smoothed_rtt_ms || 0}ms · Retrans ${net.retrans_total || 0}`;

  renderNetLiveCanvas(el("netLiveCanvas"), state.net_history || []);

  const isWsl = state.settings?.environment === "wsl2";
  const sockets = net.sockets || [];
  const wslSockets = net.wsl?.sockets || [];
  if (isWsl) {
    el("socketCountPill").textContent = `${wslSockets.length} socket (WSL2)`;
    el("socketsTableWrap").innerHTML = wslSockets.length
      ? `<table><thead><tr><th>Local Port</th><th>Remote IP (WSL2)</th><th>RTT</th><th>Acked</th><th>Recv</th><th>Retrans</th></tr></thead><tbody>${wslSockets
          .map(
            (s) =>
              `<tr><td>${s.local_port}</td><td>${escapeHtml(s.remote_ip)}</td><td>${s.rtt_ms || "--"}ms</td><td>${fmtTok(s.bytes_acked)}</td><td>${fmtTok(s.bytes_received)}</td><td>${s.retrans || 0}</td></tr>`
          )
          .join("")}</tbody></table>`
      : `<div class="text-muted">Chưa có socket WSL2 :443 (${escapeHtml(wslKa.label || "WSL2 chưa chạy")})</div>`;
  } else {
    el("socketCountPill").textContent = `${sockets.length} socket`;
    el("socketsTableWrap").innerHTML = sockets.length
      ? `<table><thead><tr><th>Local Port</th><th>Remote IP</th><th>Trạng thái</th><th>Out</th><th>In</th><th>RTT</th></tr></thead><tbody>${sockets
          .map(
            (s) =>
              `<tr><td>${s.local_port}</td><td>${escapeHtml(s.remote_ip)}${s.is_google ? " (GG)" : ""}</td><td>${escapeHtml(s.state)}</td><td>${fmtTok(s.data_bytes_out)}</td><td>${fmtTok(s.data_bytes_in)}</td><td>${s.smoothed_rtt_ms || "--"}ms</td></tr>`
          )
          .join("")}</tbody></table>`
      : `<div class="text-muted">Không có kết nối :443 nào đang mở.</div>`;
  }

  const pids = proc.target_pids || [];
  el("procPidPill").textContent = `PID ${pids.join(", ") || "--"}`;
  const desc = proc.descendants || [];
  el("procsListWrap").innerHTML = desc.length
    ? `<table><thead><tr><th>PID</th><th>PPID</th><th>Tiến trình</th><th>Loại</th></tr></thead><tbody>${desc
        .map(
          (p) =>
            `<tr><td>${p.pid}</td><td>${p.ppid}</td><td>${escapeHtml(p.name)}</td><td>${p.is_tool_exec ? '<span class="text-cyan">Tool Local</span>' : "Helper"}</td></tr>`
        )
        .join("")}</tbody></table>`
    : `<div class="text-muted">Không có tiến trình con nào đang chạy.</div>`;
}

function syncSelectors(state) {
  const set = state.settings || {};
  const scope = set.view_scope || "parallel";
  const win = set.parallel_window || "active";

  document.querySelectorAll("[data-scope]").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-scope") === scope);
  });
  document.querySelectorAll("[data-window]").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-window") === win);
  });

  el("parallelWindowGroup").classList.toggle("hidden", scope !== "parallel");
  el("workspaceSelectGroup").classList.toggle("hidden", scope !== "workspace");
  el("sessionSelectGroup").classList.toggle("hidden", scope !== "session");
  el("chkIncludeSubagents").checked = Boolean(set.include_subagents);

  // Sync workspace dropdown
  const wsSel = el("workspaceSelect");
  const projects = state.projects || [];
  const wsHash = projects.map((p) => `${p.project_name}:${p.session_count}`).join("|");
  if (wsSel.dataset.hash !== wsHash) {
    wsSel.innerHTML = projects
      .map((p) => `<option value="${escapeHtml(p.project_name)}">${escapeHtml(p.project_name)} (${p.session_count} phiên)</option>`)
      .join("");
    wsSel.dataset.hash = wsHash;
  }
  const activeWs = set.selected_workspace || state.active_session?.project_name || projects[0]?.project_name || "";
  if (activeWs) wsSel.value = activeWs;

  // Sync session dropdown grouped by project
  const sel = el("sessionSelect");
  const sessions = state.sessions || [];
  const activeId = state.active_session?.session_id || "";
  const sessHash = sessions.map((s) => `${s.session_id}:${s.title}:${s.llm_steps}:${s.project_name}`).join("|");
  if (sel.dataset.hash !== sessHash) {
    const groups = new Map();
    for (const s of sessions) {
      const p = s.project_name || "Chưa gắn dự án";
      if (!groups.has(p)) groups.set(p, []);
      groups.get(p).push(s);
    }
    sel.innerHTML = Array.from(groups.entries())
      .map(
        ([proj, list]) =>
          `<optgroup label="${escapeHtml(proj)}">${list
            .map((s) => `<option value="${escapeHtml(s.session_id)}">${escapeHtml(s.title)} (${s.llm_steps})</option>`)
            .join("")}</optgroup>`
      )
      .join("");
    sel.dataset.hash = sessHash;
  }
  if (activeId) sel.value = activeId;
}

function renderAll(state) {
  latestState = state;
  const set = state.settings || {};
  const net = state.network || {};
  const guard = state.guardian || {};
  const proc = state.process || {};
  const sav = state.savings || {};

  el("modeBadge").textContent = net.telemetry_mode === "FULL_KERNEL_ESTATS" ? "ESTATS" : "USER";
  el("ramBadge").textContent = `RAM ${proc.self_ram_mb || 0} MB`;
  el("savedBadge").textContent = `Tiết kiệm +${fmtTok(sav.run_total_saved_tokens || 0)}`;
  el("btnToggleSound").textContent = set.sound_enabled ? "Chuông: Bật" : "Chuông: Tắt";
  el("chkSound").checked = Boolean(set.sound_enabled);

  const gBadge = el("guardBadge");
  gBadge.textContent = guard.guard_active
    ? `Guard: ${guard.guarded_warm_count || 0} phiên ấm`
    : `Guard: chờ (${Math.round((set.auto_guard_tokens || 50000) / 1000)}k)`;
  gBadge.className = `meta-item${guard.guard_active ? " text-green" : ""}`;

  el("btnEnvWin").classList.toggle("active", set.environment !== "wsl2");
  el("btnEnvWsl").classList.toggle("active", set.environment === "wsl2");
  el("wslDistroLabel").textContent = set.wsl_distro || "Ubuntu-22.04";
  el("btnAutoFollow").classList.toggle("active", Boolean(set.auto_follow));

  syncSelectors(state);

  const alertObj = guard.triggered_alert;
  if (alertObj && alertObj.id !== lastAlertId) {
    lastAlertId = alertObj.id;
    if (set.sound_enabled) playAlertTone(alertObj.level);
  }

  renderPhaseBanner(state);
  renderParallelDock(state);
  renderOverview(state);
  renderStepsTab(state);
  renderNetworkTab(state);

  if (el("tab-projects").classList.contains("active")) {
    renderProjectsTab(state, false);
  }
  if (el("tab-agent").classList.contains("active")) {
    renderAgentTab(state, false);
  }
}

function hydrateFilterForm(cfg) {
  if (!cfg) return;
  el("selFilterMode").value = cfg.mode || "standard";
  el("chkAutoStrictAnthropic").checked = Boolean(cfg.auto_strict_anthropic);
  el("chkBlockSecrets").checked = Boolean(cfg.block_secrets);
  el("chkBlockAupHard").checked = Boolean(cfg.block_aup_hard);
  el("chkWarnSensitive").checked = Boolean(cfg.warn_sensitive_context);
  el("chkWarnInjection").checked = Boolean(cfg.warn_prompt_injection);
  el("txtCustomBlock").value = (cfg.custom_block_terms || []).join("\n");
  el("txtCustomWarn").value = (cfg.custom_warn_terms || []).join("\n");
  el("txtCustomAllow").value = (cfg.allowlist_terms || []).join("\n");
}

function renderAgentTab(state, forceForm) {
  const adv = state.tier_advisor || {};
  const custom = state.customizations || {};
  const pre = state.preflight || {};
  const cfg = pre.config || {};

  const tierCls = adv.severity === "warn" ? "text-yellow" : "text-green";
  el("tierCurrentBadge").textContent = `${adv.current_tier || "--"} · ${adv.current_model || "--"}`;
  el("tierHeadline").textContent = adv.headline || "Đang phân tích phiên...";
  el("tierHeadline").className = `advisor-headline ${tierCls}`;
  el("tierDetail").textContent = adv.detail || "";
  el("tierRecommended").textContent = adv.recommended_model || "--";
  el("tierCacheSafety").textContent = adv.cache_switch_safe
    ? "An toàn đổi ngay (không tốn phí rớt Cache)"
    : `Cache đang ấm (${fmtTok(adv.current_context || 0)} · còn ${fmtMMSS(adv.ttl_remaining_s || 0)}) — giữ nốt pha`;
  el("tierCacheSafety").className = adv.cache_switch_safe ? "text-green" : "text-yellow";

  const ovTok = Number(custom.total_fixed_overhead_tokens || 0);
  el("customOverheadPill").textContent = `~${fmtTok(ovTok)} tok cố định`;
  el("customOverheadPill").className = `meta-mono${custom.overhead_warning ? " text-yellow" : ""}`;
  el("customWorkspaceLabel").textContent = custom.workspace_path || "Chưa xác định";

  const hk = custom.hud_hook || {};
  el("customHookStatus").textContent = hk.installed
    ? (hk.enabled ? "Đang BẬT (PreInvocation + PreToolUse)" : "Đã cài · Đang TẮT")
    : "Chưa cài vào ~/.gemini/config/hooks.json";
  el("customHookStatus").className = hk.installed && hk.enabled ? "text-green" : "text-yellow";
  el("customStrategyStatus").textContent = `${custom.has_model_strategy_skill ? "Skill: Đã cài" : "Skill: Chưa có"} · ${custom.has_workspace_model_rule ? "Rule dự án: Đã có" : "Rule dự án: Chưa tạo"}`;

  const rules = custom.rules || [];
  const skills = custom.skills || [];
  const rowsHtml = [
    ...rules.map(
      (r) =>
        `<div class="custom-item-row"><span><strong>[Rule/${escapeHtml(r.scope)}]</strong> ${escapeHtml(r.name)}</span><span class="meta-mono">${r.always_on ? "always_on" : escapeHtml(r.trigger)} · ~${r.est_tokens} tok</span></div>`
    ),
    ...skills.map(
      (s) =>
        `<div class="custom-item-row"><span><strong>[Skill/${escapeHtml(s.scope)}]</strong> ${escapeHtml(s.name)}</span><span class="meta-mono">meta ~${s.meta_tokens} / full ~${s.full_tokens} tok</span></div>`
    ),
  ];
  el("customItemsWrap").innerHTML = rowsHtml.length
    ? rowsHtml.join("")
    : `<div class="text-muted">Chưa phát hiện Rule hoặc Skill tùy chỉnh.</div>`;

  el("filterModePill").textContent = String(cfg.mode || "standard").toUpperCase();
  if (!filterFormHydrated || forceForm) {
    hydrateFilterForm(cfg);
    filterFormHydrated = true;
  }

  const mStats = adv.model_stats || [];
  el("modelStatsCountPill").textContent = `${mStats.length} model`;
  if (!mStats.length) {
    el("modelStatsTableWrap").innerHTML = `<div class="text-muted">Chưa có dữ liệu bước LLM theo model.</div>`;
  } else {
    el("modelStatsTableWrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Model</th><th>Tầng</th><th>Bước</th><th>Cache %</th><th>Fresh</th><th>tok/s</th></tr></thead>
        <tbody>
          ${mStats
            .map(
              (m) => `<tr>
                <td>${escapeHtml(m.model)}</td>
                <td><span class="meta-mono">${escapeHtml(m.tier)}</span></td>
                <td>${m.steps}</td>
                <td class="${m.cache_pct >= 70 ? "text-green" : "text-yellow"}">${m.cache_pct}%</td>
                <td class="text-red">${fmtTok(m.total_fresh_input)}</td>
                <td>${m.avg_tps || "--"}</td>
              </tr>`
            )
            .join("")}
        </tbody>
      </table>
    `;
  }

  const events = pre.recent_events || [];
  if (!events.length) {
    el("filterEventsTableWrap").innerHTML = `<div class="text-muted">Chưa ghi nhận cảnh báo hoặc lượt chặn nào.</div>`;
  } else {
    el("filterEventsTableWrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Lúc</th><th>Nguồn</th><th>Quyết định</th><th>Luật khớp</th></tr></thead>
        <tbody>
          ${events
            .map((ev) => {
              const cls = ev.decision === "BLOCK" ? "text-red" : "text-yellow";
              return `<tr>
                <td class="meta-mono">${fmtClock(ev.ts)}</td>
                <td>${escapeHtml(ev.source || "--")}</td>
                <td class="${cls}"><strong>${escapeHtml(ev.decision)}</strong></td>
                <td title="${escapeHtml(ev.snippet || "")}">${escapeHtml((ev.labels || ev.rule_ids || []).join("; "))}</td>
              </tr>`;
            })
            .join("")}
        </tbody>
      </table>
    `;
  }
}

function openDeleteModal(req) {
  pendingDeleteRequest = req;
  el("deleteModalTitle").textContent = req.title;
  el("deleteModalDesc").textContent = req.desc;
  el("deleteModalError").classList.add("hidden");
  el("deleteModalError").textContent = "";
  const hideRadio = document.querySelector('input[name="deleteMode"][value="hide"]');
  if (hideRadio) hideRadio.checked = true;
  el("deleteModal").classList.remove("hidden");
}

function closeDeleteModal() {
  pendingDeleteRequest = null;
  el("deleteModal").classList.add("hidden");
}

async function copyHandoffForSession(sid, textOverride = "") {
  let md = textOverride;
  const targetSid = sid || el("sessionSelect").value || latestState?.active_session?.session_id || "";
  if (!md) {
    const res = await fetch(`/api/handoff?session_id=${encodeURIComponent(targetSid)}&claim=1`).then((r) => r.json());
    md = res.markdown || "";
    el("handoffTextarea").value = md;
    if (res.session_id) el("handoffTextarea").dataset.sid = res.session_id;
  } else if (targetSid) {
    fetch(`/api/handoff?session_id=${encodeURIComponent(targetSid)}&claim=1`).catch(() => {});
  }
  if (navigator.clipboard && md) {
    await navigator.clipboard.writeText(md);
  }
}

function connectWs() {
  if (hudStoppedByUser) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  activeWs = ws;
  ws.onopen = () => {
    el("liveBadge").textContent = "LIVE";
    el("liveBadge").className = "status-tag status-live";
  };
  ws.onmessage = (ev) => {
    try {
      renderAll(JSON.parse(ev.data));
    } catch (_) {}
  };
  ws.onclose = () => {
    if (hudStoppedByUser) {
      el("liveBadge").textContent = "ĐÃ TẮT";
      el("liveBadge").className = "status-tag status-offline";
      return;
    }
    el("liveBadge").textContent = "MẤT KẾT NỐI";
    el("liveBadge").className = "status-tag status-offline";
    wsReconnectTimer = setTimeout(connectWs, 1500);
  };
}

function bindEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
  });

  document.querySelectorAll("[data-scope]").forEach((btn) => {
    btn.addEventListener("click", () => {
      postJson("/api/select_session", { view_scope: btn.getAttribute("data-scope") });
    });
  });

  document.querySelectorAll("[data-window]").forEach((btn) => {
    btn.addEventListener("click", () => {
      postJson("/api/select_session", { view_scope: "parallel", parallel_window: btn.getAttribute("data-window") });
    });
  });

  el("workspaceSelect").addEventListener("change", (ev) => {
    postJson("/api/select_session", { view_scope: "workspace", selected_workspace: ev.target.value });
  });

  el("chkIncludeSubagents").addEventListener("change", (ev) => {
    postJson("/api/select_session", { include_subagents: ev.target.checked });
  });

  el("parallelDock").addEventListener("click", (ev) => {
    const handoffBtn = ev.target.closest("[data-dock-handoff]");
    if (handoffBtn) {
      ev.stopPropagation();
      copyHandoffForSession(handoffBtn.getAttribute("data-dock-handoff"));
      return;
    }
    const card = ev.target.closest("[data-dock-sid]");
    if (card) {
      const sid = card.getAttribute("data-dock-sid");
      postJson("/api/select_session", { session_id: sid, auto_follow: false, view_scope: "session" });
    }
  });

  el("btnJumpUrgent").addEventListener("click", (ev) => {
    const sid = ev.currentTarget.dataset.sid;
    if (sid) postJson("/api/select_session", { session_id: sid, auto_follow: false, view_scope: "session" });
  });

  el("btnHandoffUrgent").addEventListener("click", (ev) => {
    copyHandoffForSession(ev.currentTarget.dataset.sid || "");
  });

  el("btnChartMode").addEventListener("click", () => {
    chartMode = chartMode === "tokens" ? "pct" : "tokens";
    el("btnChartMode").textContent = chartMode === "tokens" ? "Hiển thị: Token" : "Hiển thị: Tỉ lệ %";
    if (latestState) renderOverview(latestState);
  });

  document.querySelectorAll("[data-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      stepFilter = btn.getAttribute("data-filter");
      document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      if (latestState) renderStepsTab(latestState);
    });
  });

  el("btnAutoFollow").addEventListener("click", () => {
    postJson("/api/select_session", { auto_follow: !(latestState?.settings?.auto_follow) });
  });

  el("sessionSelect").addEventListener("change", (ev) => {
    postJson("/api/select_session", { session_id: ev.target.value, auto_follow: false, view_scope: "session" });
  });

  el("btnPinSession").addEventListener("click", () => {
    const sid = el("sessionSelect").value;
    if (sid) postJson("/api/select_session", { session_id: sid, auto_follow: false });
  });

  el("btnRenameSession").addEventListener("click", () => {
    const sid = el("sessionSelect").value;
    if (!sid) return;
    const alias = prompt("Nhập tên gợi nhớ cho phiên này (để trống để về mặc định):", latestState?.active_session?.alias || "");
    if (alias !== null) postJson("/api/rename_session", { session_id: sid, alias });
  });

  el("btnDeleteCurrent").addEventListener("click", () => {
    const sid = el("sessionSelect").value;
    if (!sid) return;
    const s = (latestState?.sessions || []).find((x) => x.session_id === sid);
    openDeleteModal({
      session_ids: [sid],
      title: "Xóa phiên đang chọn",
      desc: `Thao tác sẽ áp dụng cho phiên "${s?.title || sid}".`,
    });
  });

  // Projects tab interactions
  el("projectsGrid").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-open-workspace]");
    if (!btn) return;
    const ws = btn.getAttribute("data-open-workspace");
    postJson("/api/select_session", { view_scope: "workspace", selected_workspace: ws });
    switchTab("overview");
  });

  el("sessionSearchInput").addEventListener("input", (ev) => {
    sessionSearchQuery = ev.target.value || "";
    if (latestState) renderProjectsTab(latestState, true);
  });

  document.querySelectorAll("[data-sfilter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      sessionListFilter = btn.getAttribute("data-sfilter");
      document.querySelectorAll("[data-sfilter]").forEach((b) => b.classList.toggle("active", b === btn));
      if (latestState) renderProjectsTab(latestState, true);
    });
  });

  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.getAttribute("data-preset");
      const labels = {
        older_24h: "tất cả phiên đã nghỉ hơn 24 giờ",
        older_7d: "tất cả phiên đã nghỉ hơn 7 ngày",
        tiny_lt3: "tất cả phiên nháp dưới 3 bước LLM",
        all_idle: "toàn bộ phiên đã nghỉ (giữ lại phiên đang chạy và phiên ghim)",
      };
      openDeleteModal({
        preset,
        title: "Dọn lịch sử phiên cũ",
        desc: `Áp dụng cho ${labels[preset] || preset}.`,
      });
    });
  });

  el("btnDeleteSelected").addEventListener("click", () => {
    const ids = Array.from(selectedForDelete);
    if (!ids.length) return;
    openDeleteModal({
      session_ids: ids,
      title: `Xóa ${ids.length} phiên đã chọn`,
      desc: `Đã chọn ${ids.length} phiên từ danh sách lịch sử.`,
    });
  });

  el("btnRestoreHidden").addEventListener("click", async () => {
    await postJson("/api/restore_hidden_sessions", {});
    lastSessionsTableSig = "";
  });

  el("multiSessionTableWrap").addEventListener("change", (ev) => {
    const target = ev.target;
    if (target.id === "chkSelectAllIdle") {
      const rows = el("multiSessionTableWrap").querySelectorAll(".chk-del-row:not(:disabled)");
      rows.forEach((chk) => {
        chk.checked = target.checked;
        const sid = chk.getAttribute("data-sid");
        if (target.checked) selectedForDelete.add(sid);
        else selectedForDelete.delete(sid);
      });
      updateBulkDeleteButton();
      return;
    }
    if (target.classList.contains("chk-del-row")) {
      const sid = target.getAttribute("data-sid");
      if (target.checked) selectedForDelete.add(sid);
      else selectedForDelete.delete(sid);
      updateBulkDeleteButton();
      return;
    }
    if (target.classList.contains("tag-select")) {
      const sid = target.getAttribute("data-tag-sid");
      postJson("/api/session_tag", { session_id: sid, tag: target.value });
    }
  });

  el("multiSessionTableWrap").addEventListener("click", (ev) => {
    const viewBtn = ev.target.closest("[data-row-view]");
    if (viewBtn) {
      const sid = viewBtn.getAttribute("data-row-view");
      postJson("/api/select_session", { session_id: sid, auto_follow: false, view_scope: "session" });
      switchTab("overview");
      return;
    }
    const handoffBtn = ev.target.closest("[data-row-handoff]");
    if (handoffBtn) {
      loadHandoffPreview(handoffBtn.getAttribute("data-row-handoff"));
      return;
    }
    const delBtn = ev.target.closest("[data-row-delete]");
    if (delBtn) {
      const sid = delBtn.getAttribute("data-row-delete");
      const s = (latestState?.sessions || []).find((x) => x.session_id === sid);
      openDeleteModal({
        session_ids: [sid],
        title: "Xóa phiên khỏi lịch sử",
        desc: `Xóa phiên "${s?.title || sid}" (${s?.llm_steps || 0} bước).`,
      });
    }
  });

  // Delete Modal controls
  el("btnCloseDeleteModal").addEventListener("click", closeDeleteModal);
  el("btnCancelDelete").addEventListener("click", closeDeleteModal);
  el("btnConfirmDelete").addEventListener("click", async () => {
    if (!pendingDeleteRequest) return;
    const modeRadio = document.querySelector('input[name="deleteMode"]:checked');
    const mode = modeRadio ? modeRadio.value : "hide";
    const body = { mode };
    if (pendingDeleteRequest.preset) body.preset = pendingDeleteRequest.preset;
    else body.session_ids = pendingDeleteRequest.session_ids || [];

    const res = await postJson("/api/delete_sessions", body);
    if (!res.ok) {
      el("deleteModalError").textContent = res.error || "Không thể xóa phiên.";
      el("deleteModalError").classList.remove("hidden");
      return;
    }
    (res.deleted_ids || []).forEach((id) => selectedForDelete.delete(id));
    updateBulkDeleteButton();
    lastSessionsTableSig = "";
    closeDeleteModal();
  });

  // Environment, Sound, Handoff, Export, Guard, Keep-Alive
  el("btnEnvWin").addEventListener("click", () => postJson("/api/select_session", { environment: "windows" }));
  el("btnEnvWsl").addEventListener("click", () => postJson("/api/select_session", { environment: "wsl2" }));

  el("btnToggleSound").addEventListener("click", () => {
    postJson("/api/settings", { sound_enabled: !(latestState?.settings?.sound_enabled) });
  });

  const doTestAlert = async () => {
    playAlertTone("TEST");
    await postJson("/api/test_alert");
  };
  el("btnTestAlert").addEventListener("click", doTestAlert);
  el("btnTestAlert2").addEventListener("click", doTestAlert);

  el("btnShutdownHud").addEventListener("click", async () => {
    if (!confirm("Tắt hẳn tiến trình KV Cache HUD đang chạy nền?")) return;
    const btn = el("btnShutdownHud");
    btn.disabled = true;
    btn.textContent = "Đang tắt...";
    hudStoppedByUser = true;
    if (wsReconnectTimer) {
      clearTimeout(wsReconnectTimer);
      wsReconnectTimer = null;
    }
    try {
      await postJson("/api/shutdown");
    } catch (_) {}
    if (activeWs && activeWs.readyState <= WebSocket.OPEN) {
      try { activeWs.close(); } catch (_) {}
    }
    el("liveBadge").textContent = "ĐÃ TẮT";
    el("liveBadge").className = "status-tag status-offline";
    el("phaseTitle").textContent = "KV Cache HUD đã tắt";
    el("phaseSub").textContent = "Bạn có thể đóng tab này hoặc mở lại từ Desktop Shortcut.";
    btn.textContent = "Đã tắt";
    window.close();
  });

  el("btnExportJson").addEventListener("click", () => {
    const sid = el("sessionSelect").value || "";
    window.open(`/api/export_json?session_id=${encodeURIComponent(sid)}`, "_blank");
  });

  el("btnCopyHandoff").addEventListener("click", () => copyHandoffForSession(""));
  el("btnCopyHandoffBox").addEventListener("click", () => {
    copyHandoffForSession(el("handoffTextarea").dataset.sid || "", el("handoffTextarea").value);
  });

  el("btnResetSavings").addEventListener("click", () => {
    if (confirm("Đặt lại bộ đếm token tiết kiệm về 0?")) {
      postJson("/api/reset_savings");
    }
  });

  el("btnSaveGuard").addEventListener("click", () => {
    postJson("/api/settings", {
      guard_mode: el("selGuardMode").value,
      auto_guard_tokens: Number(el("inpGuardTokens").value || 50000),
      sound_enabled: el("chkSound").checked,
      toast_enabled: el("chkToast").checked,
    });
  });

  const showKaResult = (res) => {
    const box = el("kaFeedback");
    box.classList.remove("hidden");
    const cmdHtml = res.powershell_cmd ? `<br><code>${escapeHtml(res.powershell_cmd)}</code>` : "";
    box.innerHTML = `${escapeHtml(res.message || "")}${cmdHtml}`;
    if (latestState && res.status) {
      latestState.network.keepalive.windows = res.status;
      renderNetworkTab(latestState);
    }
  };
  el("btnKaEnable").addEventListener("click", async () => showKaResult(await postJson("/api/keepalive/enable")));
  el("btnKaRestore").addEventListener("click", async () => showKaResult(await postJson("/api/keepalive/restore")));
  el("btnKaRefresh").addEventListener("click", async () => {
    const res = await fetch("/api/network_status").then((r) => r.json());
    if (latestState && res.keepalive) {
      latestState.network.keepalive = res.keepalive;
      renderNetworkTab(latestState);
    }
  });

  // Tab 5: Agent Tier Advisor, Customizations & Pre-Invocation Filter
  const copyTemplate = async (key) => {
    const txt = latestState?.tier_advisor?.prompt_templates?.[key] || "";
    if (!txt || !navigator.clipboard) return;
    await navigator.clipboard.writeText(txt);
    const toast = el("tierCopyToast");
    toast.classList.remove("hidden");
    setTimeout(() => toast.classList.add("hidden"), 1800);
  };
  el("btnCopyTplStrategy").addEventListener("click", () => copyTemplate("model_strategy"));
  el("btnCopyTplSwarm").addEventListener("click", () => copyTemplate("swarm_tiered"));
  el("btnCopyTplBoost").addEventListener("click", () => copyTemplate("boost_debug"));
  el("btnCopyTplGoal").addEventListener("click", () => copyTemplate("goal_bounded"));

  const showCustomFeedback = (msg) => {
    const box = el("customFeedback");
    box.textContent = msg;
    box.classList.remove("hidden");
  };
  el("btnInstallHook").addEventListener("click", async () => {
    const res = await postJson("/api/install_hooks", { enabled: true, include_tool_guard: true });
    showCustomFeedback(res.message || res.error || "Đã cập nhật hooks.json.");
    if (latestState && res.customizations) {
      latestState.customizations = res.customizations;
      renderAgentTab(latestState, false);
    }
  });
  el("btnDisableHook").addEventListener("click", async () => {
    const res = await postJson("/api/install_hooks", { enabled: false, include_tool_guard: true });
    showCustomFeedback(res.message || res.error || "Đã tạm tắt hook.");
    if (latestState && res.customizations) {
      latestState.customizations = res.customizations;
      renderAgentTab(latestState, false);
    }
  });
  el("btnGenModelRule").addEventListener("click", async () => {
    const ws = latestState?.customizations?.workspace_path || "";
    if (!confirm(`Ghi file .agents/rules/model-strategy.md vào workspace:\n${ws || "(mặc định)"}?`)) return;
    const res = await postJson("/api/generate_model_rule", { workspace_path: ws });
    showCustomFeedback(res.ok ? `Đã tạo Rule tại: ${res.path} (~${res.est_tokens} tokens)` : (res.error || "Lỗi tạo rule."));
    if (latestState && res.customizations) {
      latestState.customizations = res.customizations;
      renderAgentTab(latestState, false);
    }
  });
  el("btnRescanCustom").addEventListener("click", async () => {
    const res = await fetch("/api/customizations").then((r) => r.json());
    if (latestState && res.customizations) {
      latestState.customizations = res.customizations;
      renderAgentTab(latestState, false);
    }
    showCustomFeedback("Đã quét lại danh sách Rules, Skills và Hooks.");
  });

  el("btnSaveFilterRules").addEventListener("click", async () => {
    const res = await postJson("/api/filter_rules", {
      mode: el("selFilterMode").value,
      auto_strict_anthropic: el("chkAutoStrictAnthropic").checked,
      block_secrets: el("chkBlockSecrets").checked,
      block_aup_hard: el("chkBlockAupHard").checked,
      warn_sensitive_context: el("chkWarnSensitive").checked,
      warn_prompt_injection: el("chkWarnInjection").checked,
      custom_block_terms: el("txtCustomBlock").value,
      custom_warn_terms: el("txtCustomWarn").value,
      allowlist_terms: el("txtCustomAllow").value,
    });
    const box = el("filterSaveFeedback");
    box.textContent = res.ok ? "Đã lưu cấu hình bộ lọc tiền gửi." : "Lỗi lưu cấu hình.";
    box.classList.remove("hidden");
  });

  el("btnCopyClaudeHook").addEventListener("click", async () => {
    const snippet = latestState?.customizations?.claude_hook_snippet || "";
    if (snippet && navigator.clipboard) {
      await navigator.clipboard.writeText(snippet);
      const box = el("filterSaveFeedback");
      box.textContent = "Đã sao chép JSON hook UserPromptSubmit cho Claude Code (~/.claude/settings.json).";
      box.classList.remove("hidden");
    }
  });

  el("btnRunSandbox").addEventListener("click", async () => {
    const text = el("txtSandboxPrompt").value || "";
    const modelName = el("selSandboxModel").value || "";
    const res = await postJson("/api/preflight_check", {
      text,
      model_name: modelName,
      source: "web_sandbox",
      record_event: true,
    });
    el("sandboxLatencyPill").textContent = `${res.elapsed_ms ?? 0} ms`;
    const box = el("sandboxVerdict");
    box.classList.remove("hidden", "verdict-pass", "verdict-warn", "verdict-block");
    const dec = res.decision || "PASS";
    if (dec === "BLOCK") box.classList.add("verdict-block");
    else if (dec === "WARN") box.classList.add("verdict-warn");
    else box.classList.add("verdict-pass");

    const findings = res.findings || [];
    if (!findings.length) {
      box.innerHTML = `<strong>PASS</strong> — Không phát hiện bí mật, từ cấm hay mẫu rủi ro chính sách.`;
    } else {
      const items = findings
        .map((f) => `<li><code>${escapeHtml(f.rule_id)}</code> [${escapeHtml(f.severity)}]: ${escapeHtml(f.label)}</li>`)
        .join("");
      box.innerHTML = `<strong>${escapeHtml(dec)}</strong> (${findings.length} phát hiện):<ul class="work-list">${items}</ul>`;
    }
    lastSandboxMaskedText = res.masked_text || "";
    el("btnMaskAndCopy").classList.toggle("hidden", !lastSandboxMaskedText);
  });

  el("btnMaskAndCopy").addEventListener("click", async () => {
    if (!lastSandboxMaskedText) return;
    el("txtSandboxPrompt").value = lastSandboxMaskedText;
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(lastSandboxMaskedText);
    }
    el("btnMaskAndCopy").classList.add("hidden");
  });

  el("btnClearFilterLogs").addEventListener("click", async () => {
    await postJson("/api/filter_events/clear");
  });
}

bindEvents();
fetch("/api/state")
  .then((r) => r.json())
  .then((data) => {
    renderAll(data);
    el("selGuardMode").value = data.settings?.guard_mode || "auto";
    el("inpGuardTokens").value = data.settings?.auto_guard_tokens || 50000;
    el("chkSound").checked = Boolean(data.settings?.sound_enabled);
    el("chkToast").checked = Boolean(data.settings?.toast_enabled);
  })
  .catch(() => {});
connectWs();
