import { useEffect, useMemo, useState } from "preact/hooks";
import { fmtClock, fmtExact, fmtSec, fmtTok } from "../api.js";
import { StepsBarChart } from "../charts.jsx";
import { Icon } from "../icons.jsx";

const PHASE_STEPS = [
  { key: "TOOL_LOCAL", label: "Tool Local", icon: "Terminal" },
  { key: "UPLOAD_WAIT_TTFB", label: "Gửi & TTFB", icon: "Wifi" },
  { key: "TPU_THINKING_STREAM", label: "TPU Stream", icon: "Cpu" },
  { key: "DISPATCH_COMMIT", label: "Chốt sổ", icon: "CheckCircle2" },
];

function fmtCacheRatioPct(ratio) {
  const n = Number(ratio || 0);
  const pct = n <= 1 ? n * 100 : n;
  return `${pct.toFixed(0)}%`;
}

export function LiveTab({ state, initialSection = "", onOpenHandoff, onJumpHygiene, onResetSavings, onOpenFile }) {
  const [stepFilter, setStepFilter] = useState("all");
  const [showAllSteps, setShowAllSteps] = useState(false);

  useEffect(() => {
    if (initialSection === "steps") {
      document.getElementById("ks-steps-section")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [initialSection]);

  const active = state?.active_session || null;
  const scope = state?.scope_summary || {};
  const fsm = state?.fsm || {};
  const savings = state?.savings || {};
  const hygiene = state?.context_hygiene || {};
  const latency = state?.latency_profile || {};
  const analytics = state?.analytics || {};
  const preflight = state?.preflight || {};
  const steps = Array.isArray(state?.steps) ? state.steps : [];

  const filteredSteps = useMemo(() => {
    const rev = [...steps].reverse();
    if (stepFilter === "miss") return rev.filter((s) => s.is_cache_miss);
    if (stepFilter === "bloat") return rev.filter((s) => s.is_bloat);
    if (stepFilter === "slow") return rev.filter((s) => Number(s.total_latency_s || 0) > 90);
    return rev;
  }, [steps, stepFilter]);

  const visibleSteps = showAllSteps ? filteredSteps.slice(0, 120) : filteredSteps.slice(0, 16);
  const cachePct = Number(scope.cache_pct ?? active?.cache_pct ?? 0);
  const curCtx = Number(active?.current_context || 0);
  const guardMetrics = savings.guard_event_metrics || {};
  const dupEst = Number(guardMetrics.dup_read_blocked_est_tokens?.tokens ?? preflight.dup_read_saved_tokens ?? 0);
  const dietEst = Number(guardMetrics.cmd_diet_compressed_est_tokens?.tokens ?? preflight.cmd_diet_saved_tokens ?? 0);
  const ttlEst = Number(guardMetrics.ttl_warning_followup_tokens?.tokens ?? savings.lifetime_guard_rescued_tokens ?? 0);
  const handoffEst = Number(
    savings.modeled_handoff_opportunity_tokens?.lifetime ?? savings.lifetime_modeled_handoff_tokens ?? 0
  );
  const totalSaved = dupEst + dietEst + ttlEst + handoffEst;
  const hygScore = Number(hygiene.score ?? 100);
  const hygTone = hygScore >= 80 ? "green" : hygScore >= 55 ? "warn" : "danger";

  const curPhase = String(fsm.phase || "IDLE_COOLING");
  const recentFiles = Array.isArray(active?.recent_files) ? active.recent_files : [];

  return (
    <div className="ks-stack">
      <section className="ks-kpi-grid">
        <div className="ks-card ks-kpi">
          <div className="ks-kpi-label">
            <Icon name="Zap" size={13} />
            <span>KV Cache Hit</span>
          </div>
          <div className={`ks-kpi-value ${cachePct >= 75 ? "t-green" : cachePct >= 45 ? "t-warn" : "t-danger"}`}>
            {cachePct.toFixed(1)}%
          </div>
          <div className="ks-kpi-sub">
            Đọc {fmtTok(scope.total_cache_read ?? active?.total_cache_read)} · Fresh{" "}
            {fmtTok(scope.total_fresh_input ?? active?.total_fresh_input)}
          </div>
        </div>

        <div className="ks-card ks-kpi">
          <div className="ks-kpi-label">
            <Icon name="Layers" size={13} />
            <span>Ngữ cảnh Phiên</span>
          </div>
          <div className={`ks-kpi-value ${curCtx >= 160_000 ? "t-danger" : curCtx >= 80_000 ? "t-warn" : ""}`}>
            {fmtTok(curCtx)}
          </div>
          <div className="ks-kpi-sub">
            {active ? `${active.llm_steps || 0} bước · Rớt ${active.cache_miss_count || 0}` : "Chưa có phiên"}
          </div>
        </div>

        <div className="ks-card ks-kpi">
          <div className="ks-kpi-label">
            <Icon name="Sparkles" size={13} />
            <span>Ước Tính Tiết Kiệm</span>
            <button type="button" className="ks-mini-link" onClick={onResetSavings} title="Đặt lại bộ đếm">
              Reset
            </button>
          </div>
          <div className="ks-kpi-value t-cyan">{fmtTok(totalSaved)}</div>
          <div className="ks-kpi-sub" title="Tách biệt khỏi Cache Hit của provider; chỉ tính guard/diet & handoff mô phỏng.">
            Diet/Dup {fmtTok(dupEst + dietEst)} · TTL/Handoff {fmtTok(ttlEst + handoffEst)}
          </div>
        </div>

        <button type="button" className="ks-card ks-kpi ks-kpi-btn" onClick={onJumpHygiene}>
          <div className="ks-kpi-label">
            <Icon name="Gauge" size={13} />
            <span>Áp Lực Ngữ Cảnh</span>
            <span className={`ks-badge ks-badge-${hygTone}`}>{hygiene.grade || "CLEAN"}</span>
          </div>
          <div className={`ks-kpi-value t-${hygTone}`}>{hygScore}/100</div>
          <div className="ks-kpi-sub ks-truncate">
            {hygiene.rot_warning ? "Áp lực ngữ cảnh cao — nên Smart Handoff" : "Bấm xem phân tích chi tiết"}
          </div>
        </button>
      </section>

      <section className="ks-card">
        <div className="ks-card-head">
          <div className="ks-card-title">
            <Icon name="Activity" size={14} />
            <span>Vòng đời 1 Step</span>
          </div>
          <span className="ks-pill ks-pill-subtle">
            {curPhase === "IDLE_COOLING" ? "Sẵn sàng" : `${curPhase} · ${fmtSec(fsm.phase_elapsed_s)}`}
          </span>
        </div>

        <div className="ks-phase-track">
          {PHASE_STEPS.map((p) => {
            const isActive =
              curPhase === p.key || (Boolean(fsm.dispatch_active) && p.key === "DISPATCH_COMMIT");
            return (
              <div key={p.key} className={`ks-phase-node ${isActive ? "is-active" : ""}`}>
                <Icon name={p.icon} size={13} />
                <span>{p.label}</span>
              </div>
            );
          })}
        </div>

        <div className="ks-inline-metrics">
          <span>TTFB TB: <strong>{fmtSec(latency.avg_ttfb_s)}</strong></span>
          <span>TPU TB: <strong>{fmtSec(latency.avg_thinking_gen_s)}</strong></span>
          <span>Tốc độ: <strong>{Number(latency.avg_tok_per_s || 0).toFixed(0)} tok/s</strong></span>
          <span>Fresh TB ấm: <strong>{fmtTok(analytics.median_warm_fresh_per_step || 0)}</strong></span>
          <span>Tệp chạm: <strong>{recentFiles.length}</strong></span>
        </div>

        {recentFiles.length > 0 && (
          <div className="ks-file-chips">
            {recentFiles.slice(-5).map((fp) => {
              const base = String(fp).split(/[\\/]/).pop() || fp;
              return (
                <button
                  key={fp}
                  type="button"
                  className="ks-chip-btn"
                  onClick={() => onOpenFile?.(fp)}
                  title={fp}
                >
                  <Icon name="FileCode2" size={12} />
                  <span>{base}</span>
                </button>
              );
            })}
          </div>
        )}
      </section>

      <section className="ks-card">
        <div className="ks-card-head">
          <div className="ks-card-title">
            <Icon name="Activity" size={14} />
            <span>40 Bước Gần Nhất</span>
          </div>
          <div className="ks-legend-inline">
            <span><i className="dot-green" />Cache</span>
            <span><i className="dot-cyan" />Fresh</span>
            <span><i className="dot-warn" />Bloat</span>
            <span><i className="dot-danger" />Miss</span>
          </div>
        </div>
        <StepsBarChart steps={steps} maxBars={40} />
      </section>

      <section className="ks-card" id="ks-steps-section">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="Clock" size={14} />
            <span>Nhật Ký Bước ({filteredSteps.length})</span>
          </div>
          <div className="ks-seg">
            {[
              { id: "all", label: "Tất cả" },
              { id: "miss", label: "Rớt Cache" },
              { id: "bloat", label: "Bloat" },
              { id: "slow", label: ">90s" },
            ].map((f) => (
              <button
                key={f.id}
                type="button"
                className={`ks-seg-btn ${stepFilter === f.id ? "is-active" : ""}`}
                onClick={() => setStepFilter(f.id)}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>

        {visibleSteps.length === 0 ? (
          <div className="ks-empty">Không có bước nào khớp bộ lọc.</div>
        ) : (
          <>
            <div className="ks-step-cards">
              {visibleSteps.map((st, idx) => (
                <div
                  key={`${st.session_id || ""}-${st.step_index}-${idx}`}
                  className={`ks-step-item ${st.is_cache_miss ? "is-miss" : st.is_bloat ? "is-bloat" : ""}`}
                >
                  <div className="ks-step-top">
                    <span className="ks-mono">#{st.step_index}</span>
                    <span className="ks-muted ks-xs">{fmtClock(st.timestamp)}</span>
                    <span className="ks-badge ks-badge-subtle">{(st.model || "Unknown").split(" ").slice(-2).join(" ")}</span>
                    {st.is_cache_miss && <span className="ks-badge ks-badge-danger">{st.miss_reason || "MISS"}</span>}
                    {st.is_bloat && <span className="ks-badge ks-badge-warn">BLOAT</span>}
                    <span className="ks-ml-auto ks-mono ks-xs">{fmtSec(st.total_latency_s)}</span>
                  </div>
                  <div className="ks-step-nums">
                    <span>Cache <strong className="t-green">{fmtTok(st.cache_read_tokens)}</strong> ({fmtCacheRatioPct(st.cache_ratio)})</span>
                    <span>Fresh <strong className={st.is_bloat ? "t-warn" : "t-cyan"}>{fmtTok(st.input_tokens)}</strong></span>
                    <span>Out <strong>{fmtTok(st.output_tokens)}</strong></span>
                    <span title={`${fmtExact(st.context_tokens)} tokens`}>Ctx <strong>{fmtTok(st.context_tokens)}</strong></span>
                  </div>
                  {Array.isArray(st.tool_calls) && st.tool_calls.length > 0 && (
                    <div className="ks-step-tools ks-truncate">
                      Tools: {st.tool_calls.slice(0, 6).join(", ")}
                    </div>
                  )}
                </div>
              ))}
            </div>
            {filteredSteps.length > 16 && (
              <div className="ks-center-row">
                <button type="button" className="ks-btn ks-btn-ghost ks-btn-sm" onClick={() => setShowAllSteps((v) => !v)}>
                  {showAllSteps ? "Thu gọn" : `Xem thêm (${Math.min(120, filteredSteps.length)} bước)`}
                </button>
              </div>
            )}
          </>
        )}
      </section>

      {hygiene.rot_warning && (
        <div className="ks-callout ks-callout-warn">
          <Icon name="AlertTriangle" size={16} />
          <div className="ks-callout-body">
            <strong>Cảnh báo phình ngữ cảnh ({hygScore}/100)</strong>
            <p>{hygiene.recommendation}</p>
          </div>
          <button type="button" className="ks-btn ks-btn-primary ks-btn-sm" onClick={() => onOpenHandoff(active?.session_id)}>
            Smart Handoff
          </button>
        </div>
      )}
    </div>
  );
}
