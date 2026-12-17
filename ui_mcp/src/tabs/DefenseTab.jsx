import { useEffect, useState } from "preact/hooks";
import { apiGet, apiPost, fmtTok } from "../api.js";
import { NetLiveUPlot } from "../charts.jsx";
import { Icon } from "../icons.jsx";

const SHIELD_TOGGLES = [
  { key: "master_enabled", label: "Khiên Tổng", icon: "ShieldCheck", desc: "Công tắc tổng toàn hệ thống" },
  { key: "cmd_diet_enabled", label: "Output Diet", icon: "Terminal", desc: "Nén log lệnh ồn", countKey: "cmd_diet_count" },
  { key: "bloat_shield_enabled", label: "Bloat Shield", icon: "Layers", desc: "Giới hạn đọc tệp lớn", countKey: "bloat_shield_count" },
  { key: "dup_read_guard_enabled", label: "Dup-Read", icon: "FileCode2", desc: "Chặn đọc lặp chưa đổi", countKey: "dup_read_blocks_count" },
  { key: "cold_cache_guard_enabled", label: "Cold-Cache", icon: "Clock", desc: "Chặn đốt quota khi hết TTL", countKey: "cold_cache_blocks_count" },
  { key: "task_spend_cap_enabled", label: "Spend Cap", icon: "Gauge", desc: "Trần tool & fresh/lượt", countKey: "spend_cap_hits_count" },
  { key: "doom_loop_enabled", label: "Doom-Loop", icon: "ShieldAlert", desc: "Phanh vòng lặp lỗi", countKey: "doom_loop_breaks_count" },
  { key: "stop_verify_gate_enabled", label: "Verify Gate", icon: "CheckCircle2", desc: "Nhắc test sau sửa code", countKey: "unverified_edit_stops_count" },
];

export function DefenseTab({ state, initialSection = "", onNotify, onGenerateRule, onSettingsChange }) {
  const preflight = state?.preflight || {};
  const cfg = preflight.config || {};
  const custom = state?.customizations || {};
  const shadow = custom.shadow_tax || {};
  const tier = state?.tier_advisor || {};
  const network = state?.network || {};
  const netDiag = state?.guardian?.network_diagnosis || {};
  const settings = state?.settings || {};

  const [openAcc, setOpenAcc] = useState(initialSection === "network" ? "network" : "shadow");
  const [sandboxText, setSandboxText] = useState("");
  const [sandboxRes, setSandboxRes] = useState(null);
  const [saving, setSaving] = useState(false);
  const [pendingKaAction, setPendingKaAction] = useState("");

  const cfgSyncKey = JSON.stringify({
    mode: cfg.mode,
    bloat_read_max_lines: cfg.bloat_read_max_lines,
    bloat_file_kb_threshold: cfg.bloat_file_kb_threshold,
    cmd_diet_max_lines: cfg.cmd_diet_max_lines,
    dup_read_window_s: cfg.dup_read_window_s,
    task_max_tool_calls: cfg.task_max_tool_calls,
    task_max_fresh_tokens: cfg.task_max_fresh_tokens,
    cold_cache_min_tokens: cfg.cold_cache_min_tokens,
    pre_swarm_hygiene_enabled: cfg.pre_swarm_hygiene_enabled,
    pre_swarm_hygiene_tokens: cfg.pre_swarm_hygiene_tokens,
    doom_loop_threshold: cfg.doom_loop_threshold,
    session_skeleton_enabled: cfg.session_skeleton_enabled,
    stop_verify_strict_continue: cfg.stop_verify_strict_continue,
    block_secrets: cfg.block_secrets,
    block_aup_hard: cfg.block_aup_hard,
    auto_strict_anthropic: cfg.auto_strict_anthropic,
    custom_block_terms: cfg.custom_block_terms,
    custom_warn_terms: cfg.custom_warn_terms,
    allowlist_terms: cfg.allowlist_terms,
  });

  // Local editable thresholds synced when config changes.
  const [draftCfg, setDraftCfg] = useState({});
  useEffect(() => {
    setDraftCfg({
      mode: cfg.mode || "standard",
      bloat_read_max_lines: cfg.bloat_read_max_lines ?? 450,
      bloat_file_kb_threshold: cfg.bloat_file_kb_threshold ?? 80,
      cmd_diet_max_lines: cfg.cmd_diet_max_lines ?? 120,
      dup_read_window_s: cfg.dup_read_window_s ?? 600,
      task_max_tool_calls: cfg.task_max_tool_calls ?? 25,
      task_max_fresh_tokens: cfg.task_max_fresh_tokens ?? 180000,
      cold_cache_min_tokens: cfg.cold_cache_min_tokens ?? 80000,
      pre_swarm_hygiene_enabled: Boolean(cfg.pre_swarm_hygiene_enabled ?? true),
      pre_swarm_hygiene_tokens: cfg.pre_swarm_hygiene_tokens ?? 60000,
      doom_loop_threshold: cfg.doom_loop_threshold ?? 3,
      session_skeleton_enabled: Boolean(cfg.session_skeleton_enabled ?? true),
      stop_verify_strict_continue: Boolean(cfg.stop_verify_strict_continue ?? false),
      block_secrets: Boolean(cfg.block_secrets ?? true),
      block_aup_hard: Boolean(cfg.block_aup_hard ?? true),
      auto_strict_anthropic: Boolean(cfg.auto_strict_anthropic ?? true),
      custom_block_terms: (cfg.custom_block_terms || []).join(", "),
      custom_warn_terms: (cfg.custom_warn_terms || []).join(", "),
      allowlist_terms: (cfg.allowlist_terms || []).join(", "),
    });
  }, [cfgSyncKey]);

  useEffect(() => {
    if (initialSection === "network") setOpenAcc("network");
  }, [initialSection]);

  const toggleShield = async (key) => {
    const nextVal = !Boolean(cfg[key]);
    const payload = { [key]: nextVal };
    if (!nextVal && (key === "master_enabled" || key === "block_secrets" || key === "block_aup_hard")) {
      payload.confirm_disable_security = true;
    }
    const res = await apiPost("/api/filter_rules", payload);
    if (res?.ok) onNotify?.(`${key}: ${nextVal ? "BẬT" : "TẮT"}`);
  };

  const saveAdvanced = async () => {
    setSaving(true);
    try {
      const splitList = (s) =>
        String(s || "")
          .split(/[,\n]/)
          .map((x) => x.trim())
          .filter(Boolean);
      const payload = {
        ...draftCfg,
        confirm_disable_security: true,
        custom_block_terms: splitList(draftCfg.custom_block_terms),
        custom_warn_terms: splitList(draftCfg.custom_warn_terms),
        allowlist_terms: splitList(draftCfg.allowlist_terms),
      };
      const res = await apiPost("/api/filter_rules", payload);
      onNotify?.(res?.ok ? "Đã lưu cấu hình khiên KenShield." : res?.error || "Lưu thất bại.");
    } finally {
      setSaving(false);
    }
  };

  const runSandbox = async () => {
    if (!sandboxText.trim()) return;
    const res = await apiPost("/api/preflight_check", {
      text: sandboxText,
      model_name: state?.active_session?.current_model || "",
      source: "sandbox",
      record_event: false,
    });
    setSandboxRes(res);
  };

  const toggleKeepAlive = async (enable) => {
    setPendingKaAction("");
    const res = await apiPost(enable ? "/api/keepalive/enable" : "/api/keepalive/restore", {
      elevate_uac: true,
      confirm: true,
    });
    onNotify?.(res?.message || (res?.ok ? "Đã cập nhật TCP Keep-Alive." : res?.error || "Thao tác thất bại."));
  };

  const rescanCustom = async () => {
    const res = await apiGet("/api/customizations");
    onNotify?.(res?.ok ? "Đã quét lại Shadow Tax & Rules/Skills/MCP." : "Quét lại thất bại.");
  };

  const toggleAcc = (id) => setOpenAcc((cur) => (cur === id ? "" : id));
  const findings = Array.isArray(shadow.findings) ? shadow.findings : [];
  const mcpBreak = Array.isArray(shadow.mcp_breakdown) ? shadow.mcp_breakdown : [];
  const sockets = Array.isArray(network.sockets) ? network.sockets : [];
  const kaWin = network.keepalive?.windows || {};

  return (
    <div className="ks-stack">
      <section className="ks-card">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="Shield" size={14} />
            <span>Bộ Khiên Chủ Động (1-Click)</span>
          </div>
          <div className="ks-xs ks-muted">
            Swarm Gate: <strong>{preflight.pre_swarm_hygiene_blocks_count || 0}</strong> · Verify Stop:{" "}
            <strong>{preflight.unverified_edit_stops_count || 0}</strong>
          </div>
        </div>

        <div className="ks-shield-grid">
          {SHIELD_TOGGLES.map((sh) => {
            const on = Boolean(cfg[sh.key]);
            const cnt = sh.countKey ? Number(preflight[sh.countKey] || 0) : null;
            return (
              <button
                key={sh.key}
                type="button"
                className={`ks-shield-tile ${on ? "is-on" : "is-off"}`}
                onClick={() => toggleShield(sh.key)}
                title={sh.desc}
              >
                <div className="ks-shield-top">
                  <Icon name={sh.icon} size={14} />
                  <span className="ks-shield-dot" />
                </div>
                <div className="ks-shield-name">{sh.label}</div>
                <div className="ks-shield-sub">
                  {on ? "BẬT" : "TẮT"}
                  {cnt !== null && cnt > 0 ? ` · ${cnt}` : ""}
                </div>
              </button>
            );
          })}
        </div>
      </section>

      <section className="ks-card">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="Cpu" size={14} />
            <span>Cố Vấn Tầng Model (Tier Advisor)</span>
          </div>
          <button type="button" className="ks-btn ks-btn-ghost ks-btn-xs" onClick={onGenerateRule}>
            <Icon name="Sparkles" size={12} />
            <span>Tạo Rule Model</span>
          </button>
        </div>
        <div className="ks-tier-box">
          <div className="ks-tier-head">
            <span className={`ks-badge ks-badge-${tier.severity === "warn" ? "warn" : "green"}`}>
              {tier.action || "KEEP"}
            </span>
            <strong>{tier.headline || "Đang theo dõi hiệu suất tầng model."}</strong>
          </div>
          <p className="ks-muted ks-sm">{tier.detail}</p>
          {tier.recommended_model && (
            <div className="ks-xs">
              Gợi ý: <strong className="t-cyan">{tier.recommended_model}</strong>
            </div>
          )}
        </div>
      </section>

      <section className="ks-accordion">
        <button type="button" className="ks-acc-trigger" onClick={() => toggleAcc("shadow")}>
          <div className="ks-card-title">
            <Icon name={openAcc === "shadow" ? "ChevronDown" : "ChevronRight"} size={14} />
            <span>Shadow Tax Auditor</span>
          </div>
          <span className={`ks-badge ${shadow.high_tax_warning ? "ks-badge-warn" : "ks-badge-green"}`}>
            {fmtTok(shadow.total_shadow_tax_tokens || 0)} tok/lượt
          </span>
        </button>

        {openAcc === "shadow" && (
          <div className="ks-acc-body">
            <div className="ks-inline-metrics">
              <span>Rules: <strong>{fmtTok(shadow.always_on_rules_tokens)}</strong></span>
              <span>Skills: <strong>{fmtTok(shadow.skill_meta_tokens)}</strong></span>
              <span>MCP Schemas: <strong>{fmtTok(shadow.mcp_schema_tokens)}</strong></span>
              <button type="button" className="ks-mini-link ks-ml-auto" onClick={rescanCustom}>
                Quét lại
              </button>
            </div>

            {findings.length > 0 ? (
              <div className="ks-findings">
                {findings.map((f, i) => (
                  <div key={i} className={`ks-finding is-${f.severity || "warn"}`}>
                    <div className="ks-finding-head">
                      <span className="ks-badge ks-badge-warn">{f.code}</span>
                      <strong>{f.target}</strong>
                      <span className="ks-ml-auto ks-mono ks-xs">{fmtTok(f.tokens)} tok</span>
                    </div>
                    <p className="ks-xs ks-muted">{f.message}</p>
                  </div>
                ))}
              </div>
            ) : (
              <div className="ks-xs t-green">Thuế nền sạch — không có Rule bloat, MCP nặng hay tiền tố động.</div>
            )}

            {mcpBreak.length > 0 && (
              <div className="ks-barlist">
                {mcpBreak.slice(0, 6).map((m) => (
                  <div key={m.server} className="ks-barlist-row">
                    <span className="ks-truncate">
                      {m.server} ({m.tool_count} tools · {m.loading_mode || "lazy"})
                    </span>
                    <span className="ks-mono ks-xs">{fmtTok(m.est_tokens)} tok</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      <section className="ks-accordion">
        <button type="button" className="ks-acc-trigger" onClick={() => toggleAcc("network")}>
          <div className="ks-card-title">
            <Icon name={openAcc === "network" ? "ChevronDown" : "ChevronRight"} size={14} />
            <span>Mạng, TCP Keep-Alive & Cảnh Báo TTL</span>
          </div>
          <span className="ks-badge ks-badge-subtle">
            RTT {Math.round(Number(network.smoothed_rtt_ms || 0))}ms
          </span>
        </button>

        {openAcc === "network" && (
          <div className="ks-acc-body">
            <NetLiveUPlot history={state?.net_history || []} />

            <div className="ks-net-controls">
              <div className="ks-xs">
                Windows Keep-Alive: <strong>{kaWin.label || "Chưa rõ"}</strong>
                {kaWin.raw_interval_ms != null ? ` (Interval ${kaWin.raw_interval_ms}ms)` : ""} · Kết nối :443:{" "}
                <strong>{sockets.length}</strong>
                {netDiag.detail ? ` · ${netDiag.detail}` : netDiag.label ? ` · ${netDiag.label}` : ""}
              </div>
              <div className="ks-xs ks-muted">
                Lưu ý Win 10/11: Ghi vào HKLM toàn máy, chỉ áp dụng cho socket bật <code>SO_KEEPALIVE</code> và cần khởi động lại Windows để hiệu lực đầy đủ.
              </div>
              <div className="ks-btn-row">
                <button
                  type="button"
                  className="ks-btn ks-btn-primary ks-btn-xs"
                  onClick={() => setPendingKaAction("enable")}
                >
                  Bật Keep-Alive 15s
                </button>
                <button
                  type="button"
                  className="ks-btn ks-btn-ghost ks-btn-xs"
                  onClick={() => setPendingKaAction("restore")}
                >
                  Mặc định
                </button>
                <button
                  type="button"
                  className="ks-btn ks-btn-ghost ks-btn-xs"
                  onClick={async () => {
                    await apiPost("/api/test_alert", {});
                    onNotify?.("Đã phát thử cảnh báo TTL.");
                  }}
                >
                  <Icon name="Bell" size={12} />
                  <span>Thử chuông</span>
                </button>
              </div>
              {pendingKaAction && (
                <div className="ks-finding is-warn">
                  <div className="ks-finding-head">
                    <strong>
                      {pendingKaAction === "enable"
                        ? "Xác nhận ghi HKLM KeepAliveTime=15000ms & KeepAliveInterval=5000ms?"
                        : "Xác nhận khôi phục Keep-Alive Registry HKLM về cấu hình ban đầu?"}
                    </strong>
                  </div>
                  <p className="ks-xs ks-muted">
                    Tác động HKLM toàn máy (socket có SO_KEEPALIVE), sẽ bật hộp thoại UAC Administrator và cần reboot Windows 10/11.
                  </p>
                  <div className="ks-btn-row">
                    <button
                      type="button"
                      className="ks-btn ks-btn-primary ks-btn-xs"
                      onClick={() => toggleKeepAlive(pendingKaAction === "enable")}
                    >
                      Xác nhận & Nâng UAC
                    </button>
                    <button
                      type="button"
                      className="ks-btn ks-btn-ghost ks-btn-xs"
                      onClick={() => setPendingKaAction("")}
                    >
                      Hủy
                    </button>
                  </div>
                </div>
              )}
            </div>

            <div className="ks-form-grid">
              <label className="ks-field">
                <span>Chế độ Cảnh báo TTL</span>
                <select
                  className="ks-input"
                  value={settings.guard_mode || "auto"}
                  onChange={(e) => onSettingsChange({ guard_mode: e.currentTarget.value })}
                >
                  <option value="auto">Tự động (&gt;= ngưỡng token)</option>
                  <option value="on">Luôn cảnh báo</option>
                  <option value="off">Tắt cảnh báo</option>
                </select>
              </label>
              <label className="ks-field">
                <span>Ngưỡng Token Auto-Guard</span>
                <input
                  type="number"
                  className="ks-input"
                  value={settings.auto_guard_tokens ?? 50000}
                  step="5000"
                  onChange={(e) => onSettingsChange({ auto_guard_tokens: Number(e.currentTarget.value) || 50000 })}
                />
              </label>
            </div>

            <div className="ks-check-row">
              <label className="ks-check">
                <input
                  type="checkbox"
                  checked={Boolean(settings.sound_enabled)}
                  onChange={(e) => onSettingsChange({ sound_enabled: e.currentTarget.checked })}
                />
                <span>Âm thanh cảnh báo</span>
              </label>
              <label className="ks-check">
                <input
                  type="checkbox"
                  checked={Boolean(settings.toast_enabled)}
                  onChange={(e) => onSettingsChange({ toast_enabled: e.currentTarget.checked })}
                />
                <span>Windows Toast</span>
              </label>
            </div>
          </div>
        )}
      </section>

      <section className="ks-accordion">
        <button type="button" className="ks-acc-trigger" onClick={() => toggleAcc("advanced")}>
          <div className="ks-card-title">
            <Icon name={openAcc === "advanced" ? "ChevronDown" : "ChevronRight"} size={14} />
            <span>Ngưỡng Khiên & Luật DLP</span>
          </div>
          <span className="ks-badge ks-badge-subtle">{cfg.mode || "standard"}</span>
        </button>

        {openAcc === "advanced" && (
          <div className="ks-acc-body">
            <div className="ks-form-grid">
              <label className="ks-field">
                <span>Chế độ kiểm duyệt</span>
                <select
                  className="ks-input"
                  value={draftCfg.mode}
                  onChange={(e) => setDraftCfg({ ...draftCfg, mode: e.currentTarget.value })}
                >
                  <option value="standard">Standard (Cân bằng)</option>
                  <option value="strict">Strict (Nghiêm ngặt)</option>
                  <option value="audit">Audit (Chỉ ghi log)</option>
                </select>
              </label>
              <label className="ks-field">
                <span>Trần đọc tệp lớn (dòng)</span>
                <input
                  type="number"
                  className="ks-input"
                  value={draftCfg.bloat_read_max_lines}
                  onInput={(e) => setDraftCfg({ ...draftCfg, bloat_read_max_lines: Number(e.currentTarget.value) })}
                />
              </label>
              <label className="ks-field">
                <span>Output Diet tối đa (dòng)</span>
                <input
                  type="number"
                  className="ks-input"
                  value={draftCfg.cmd_diet_max_lines}
                  onInput={(e) => setDraftCfg({ ...draftCfg, cmd_diet_max_lines: Number(e.currentTarget.value) })}
                />
              </label>
              <label className="ks-field">
                <span>Ngưỡng Cold-Cache (token)</span>
                <input
                  type="number"
                  className="ks-input"
                  value={draftCfg.cold_cache_min_tokens}
                  step="10000"
                  onInput={(e) => setDraftCfg({ ...draftCfg, cold_cache_min_tokens: Number(e.currentTarget.value) })}
                />
              </label>
              <label className="ks-field">
                <span>Trần Tool Calls / lượt</span>
                <input
                  type="number"
                  className="ks-input"
                  value={draftCfg.task_max_tool_calls}
                  onInput={(e) => setDraftCfg({ ...draftCfg, task_max_tool_calls: Number(e.currentTarget.value) })}
                />
              </label>
              <label className="ks-field">
                <span>Ngưỡng Doom-Loop (lần)</span>
                <input
                  type="number"
                  className="ks-input"
                  value={draftCfg.doom_loop_threshold}
                  onInput={(e) => setDraftCfg({ ...draftCfg, doom_loop_threshold: Number(e.currentTarget.value) })}
                />
              </label>
            </div>

            <div className="ks-check-row">
              <label className="ks-check">
                <input
                  type="checkbox"
                  checked={draftCfg.pre_swarm_hygiene_enabled}
                  onChange={(e) => setDraftCfg({ ...draftCfg, pre_swarm_hygiene_enabled: e.currentTarget.checked })}
                />
                <span>Pre-Swarm Gate</span>
              </label>
              <label className="ks-check">
                <input
                  type="checkbox"
                  checked={draftCfg.stop_verify_strict_continue}
                  onChange={(e) => setDraftCfg({ ...draftCfg, stop_verify_strict_continue: e.currentTarget.checked })}
                />
                <span>Ép test trước khi dừng</span>
              </label>
              <label className="ks-check">
                <input
                  type="checkbox"
                  checked={draftCfg.block_secrets}
                  onChange={(e) => setDraftCfg({ ...draftCfg, block_secrets: e.currentTarget.checked })}
                />
                <span>Chặn Secret DLP</span>
              </label>
            </div>

            <label className="ks-field">
              <span>Từ khóa CẤM (ngăn cách dấu phẩy)</span>
              <input
                type="text"
                className="ks-input"
                value={draftCfg.custom_block_terms}
                onInput={(e) => setDraftCfg({ ...draftCfg, custom_block_terms: e.currentTarget.value })}
              />
            </label>
            <label className="ks-field">
              <span>Từ khóa CẢNH BÁO</span>
              <input
                type="text"
                className="ks-input"
                value={draftCfg.custom_warn_terms}
                onInput={(e) => setDraftCfg({ ...draftCfg, custom_warn_terms: e.currentTarget.value })}
              />
            </label>
            <label className="ks-field">
              <span>Allowlist (bỏ qua cảnh báo)</span>
              <input
                type="text"
                className="ks-input"
                value={draftCfg.allowlist_terms}
                onInput={(e) => setDraftCfg({ ...draftCfg, allowlist_terms: e.currentTarget.value })}
              />
            </label>

            <div className="ks-btn-row">
              <button type="button" className="ks-btn ks-btn-primary ks-btn-sm" disabled={saving} onClick={saveAdvanced}>
                {saving ? "Đang lưu..." : "Lưu cấu hình"}
              </button>
            </div>
          </div>
        )}
      </section>

      <section className="ks-accordion">
        <button type="button" className="ks-acc-trigger" onClick={() => toggleAcc("sandbox")}>
          <div className="ks-card-title">
            <Icon name={openAcc === "sandbox" ? "ChevronDown" : "ChevronRight"} size={14} />
            <span>Preflight DLP Sandbox</span>
          </div>
          <span className="ks-badge ks-badge-subtle">Kiểm thử</span>
        </button>

        {openAcc === "sandbox" && (
          <div className="ks-acc-body">
            <textarea
              className="ks-textarea"
              rows={3}
              placeholder="Dán đoạn prompt hoặc lệnh muốn thử kiểm duyệt DLP..."
              value={sandboxText}
              onInput={(e) => setSandboxText(e.currentTarget.value)}
            />
            <div className="ks-btn-row">
              <button type="button" className="ks-btn ks-btn-primary ks-btn-xs" onClick={runSandbox}>
                <Icon name="Play" size={12} />
                <span>Chạy kiểm thử</span>
              </button>
            </div>
            {sandboxRes && (
              <div className={`ks-callout ks-callout-${sandboxRes.decision === "BLOCK" ? "danger" : sandboxRes.decision === "WARN" ? "warn" : "green"}`}>
                <strong>Quyết định: {sandboxRes.decision}</strong>
                {Array.isArray(sandboxRes.findings) && sandboxRes.findings.length > 0 && (
                  <ul className="ks-reason-list">
                    {sandboxRes.findings.map((f, i) => (
                      <li key={i}>
                        <code>{f.rule_id}</code>: {f.label}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
