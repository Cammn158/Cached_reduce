import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import {
  apiGet,
  apiPost,
  fmtTok,
  fmtTtl,
  getMcpBridge,
  mapExternalTab,
  playWebAlertChime,
  safeCopyText,
} from "./api.js";
import { ConfirmDialog, InputDialog, ModalDialog } from "./components/ModalDialog.jsx";
import { BrandLogo, Icon } from "./icons.jsx";
import { DefenseTab } from "./tabs/DefenseTab.jsx";
import { LabTab } from "./tabs/LabTab.jsx";
import { LiveTab } from "./tabs/LiveTab.jsx";
import { SessionsTab } from "./tabs/SessionsTab.jsx";

const TABS = [
  { id: "live", label: "Live", icon: "Activity" },
  { id: "sessions", label: "Sessions", icon: "FolderGit2" },
  { id: "defense", label: "Defense", icon: "Shield" },
  { id: "lab", label: "Lab", icon: "Sparkles" },
];

export function App() {
  const [state, setState] = useState(null);
  const [tab, setTab] = useState("live");
  const [defenseSec, setDefenseSec] = useState("");
  const [dockExpanded, setDockExpanded] = useState(false);
  const [toast, setToast] = useState("");
  const [connected, setConnected] = useState(false);

  // Dialog states replacing window.prompt / window.confirm cleanly inside sandboxed iframes.
  const [renameTarget, setRenameTarget] = useState(null);
  const [tagTarget, setTagTarget] = useState(null);
  const [confirmDlg, setConfirmDlg] = useState(null);
  const [handoffDlg, setHandoffDlg] = useState(null);
  const [rulePreviewDlg, setRulePreviewDlg] = useState(null);

  const toastTimerRef = useRef(null);
  const lastAlertTsRef = useRef(0);
  const bridge = getMcpBridge();
  const isMcp = Boolean(bridge);

  const notify = useCallback((msg) => {
    setToast(String(msg || ""));
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    toastTimerRef.current = setTimeout(() => setToast(""), 3400);
  }, []);

  const applyIncomingState = useCallback((next) => {
    if (!next || typeof next !== "object") return;
    setState(next);
    setConnected(true);

    if (next.initial_tab) {
      const mapped = mapExternalTab(next.initial_tab);
      setTab(mapped.tab);
      if (mapped.section) setDefenseSec(mapped.section);
    }

    const g = next.guardian;
    const sndOn = Boolean(next.settings?.sound_enabled);
    if (sndOn && g?.alert_ts && g.alert_ts > lastAlertTsRef.current && g.alert_level && g.alert_level !== "ok") {
      lastAlertTsRef.current = g.alert_ts;
      playWebAlertChime(g.alert_level);
    }
  }, []);

  useEffect(() => {
    let alive = true;
    let pollTimer = null;
    let ws = null;

    if (bridge) {
      bridge.onStatePush?.((s) => alive && applyIncomingState(s));
      const doPoll = async () => {
        if (!alive) return;
        if (!document.hidden) {
          try {
            const s = await bridge.pollState(false);
            if (alive && s && s.settings) applyIncomingState(s);
          } catch (_) {}
        }
        if (alive) pollTimer = setTimeout(doPoll, 1200);
      };
      bridge.ready?.().then(() => {
        if (alive) doPoll();
      });
      const onVis = () => {
        if (!document.hidden && alive) {
          bridge.pollState(false).then((s) => alive && s?.settings && applyIncomingState(s)).catch(() => {});
        }
      };
      document.addEventListener("visibilitychange", onVis);
      return () => {
        alive = false;
        if (pollTimer) clearTimeout(pollTimer);
        document.removeEventListener("visibilitychange", onVis);
      };
    }

    // Standalone Web HUD: WebSocket + HTTP fallback.
    apiGet("/api/state").then((s) => alive && applyIncomingState(s)).catch(() => {});
    const connectWs = () => {
      if (!alive) return;
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${location.host}/ws`);
      ws.onmessage = (ev) => {
        if (!alive || document.hidden) return;
        try {
          applyIncomingState(JSON.parse(ev.data));
        } catch (_) {}
      };
      ws.onopen = () => alive && setConnected(true);
      ws.onclose = () => {
        if (!alive) return;
        setConnected(false);
        pollTimer = setTimeout(connectWs, 1500);
      };
    };
    connectWs();
    return () => {
      alive = false;
      if (pollTimer) clearTimeout(pollTimer);
      try {
        ws?.close();
      } catch (_) {}
    };
  }, [bridge, applyIncomingState]);

  const active = state?.active_session || null;
  const fsm = state?.fsm || {};
  const liveSessions = Array.isArray(state?.live_sessions) ? state.live_sessions : [];
  const ttl = Number(active?.ttl_remaining_s ?? fsm.ttl_remaining_s ?? 0);
  const ttlRatio = Math.max(0, Math.min(1, ttl / 300));
  const curCtx = Number(active?.current_context || 0);
  const cachePct = Number(active?.cache_pct ?? state?.scope_summary?.cache_pct ?? 0);
  const ttlTone = ttl <= 0 ? (curCtx >= 50_000 ? "danger" : "muted") : ttl <= 60 ? "warn" : "green";
  const ctaUrgent = ttl <= 0 && curCtx >= 50_000;

  const openHandoff = async (sid) => {
    const targetSid = sid || active?.session_id || "";
    const res = await apiGet(`/api/handoff?session_id=${encodeURIComponent(targetSid)}&claim=0`);
    if (res?.markdown) {
      setHandoffDlg({ session_id: targetSid, markdown: res.markdown, claiming: false });
    } else {
      notify("Chưa có dữ liệu phiên để tạo Handoff.");
    }
  };

  const confirmHandoffCutloss = async (openNew) => {
    if (!handoffDlg) return;
    setHandoffDlg((prev) => (prev ? { ...prev, claiming: true } : null));
    try {
      const res = await apiGet(`/api/handoff?session_id=${encodeURIComponent(handoffDlg.session_id)}&claim=1`);
      const md = res?.markdown || handoffDlg.markdown;
      if (openNew && bridge && bridge.canSendMessage?.()) {
        await bridge.openNewSessionWithHandoff(md);
        notify(`Đã mở phiên mới & chốt tiết kiệm ${fmtTok(res?.claimed_saved_tokens || 0)} tok.`);
      } else {
        const copied = await safeCopyText(md);
        notify(
          copied
            ? `Đã sao chép Smart Handoff (+${fmtTok(res?.claimed_saved_tokens || 0)} tok).`
            : "Đã tạo Smart Handoff (chọn thủ công để sao chép).",
        );
      }
      setHandoffDlg(null);
    } catch (err) {
      notify(`Lỗi Handoff: ${err?.message || err}`);
      setHandoffDlg((prev) => (prev ? { ...prev, claiming: false } : null));
    }
  };

  const selectSession = async (sid) => {
    await apiPost("/api/select_session", { session_id: sid, auto_follow: false });
  };

  const toggleAutoFollow = async () => {
    const next = !Boolean(state?.settings?.auto_follow);
    await apiPost("/api/select_session", { auto_follow: next });
    notify(next ? "Bật tự động bám phiên mới nhất." : "Đã ghim phiên hiện tại.");
  };

  const handleSettingsChange = async (patch) => {
    const res = await apiPost("/api/settings", patch);
    if (res?.ok) notify("Đã cập nhật cài đặt.");
  };

  const handleDeleteSessions = (payload) => {
    const isPreset = Boolean(payload?.preset);
    setConfirmDlg({
      title: isPreset ? "Ẩn các phiên đã nguội?" : "Ẩn phiên khỏi danh sách?",
      message: isPreset
        ? "Chỉ ẩn các phiên đã hết TTL và không chạy (phiên đang chạy luôn được khóa bảo vệ)."
        : "Phiên sẽ được ẩn khỏi danh sách và có thể khôi phục bất kỳ lúc nào.",
      confirmLabel: "Ẩn phiên",
      danger: true,
      onConfirm: async () => {
        setConfirmDlg(null);
        const res = await apiPost("/api/delete_sessions", payload);
        if (res?.ok) {
          notify(`Đã ẩn ${(res.deleted_ids || []).length} phiên.`);
        } else {
          notify(res?.error || "Không thể ẩn phiên.");
        }
      },
    });
  };

  const handleRestoreHidden = async () => {
    const res = await apiPost("/api/restore_hidden_sessions", {});
    if (res?.ok) notify(`Đã khôi phục ${res.restored_count ?? (res.restored_ids || []).length} phiên ẩn.`);
  };

  const handleExportJson = async (sid) => {
    const res = await apiGet(`/api/export_json?session_id=${encodeURIComponent(sid || "")}`);
    if (res?.json_text) {
      const ok = await safeCopyText(res.json_text);
      notify(ok ? `Đã sao chép JSON (${res.filename}).` : "Đã xuất JSON.");
    } else if (!isMcp) {
      window.open(`/api/export_json?session_id=${encodeURIComponent(sid || "")}`, "_blank");
    }
  };

  const handleGenerateRule = async () => {
    const prev = await apiPost("/api/generate_model_rule", { preview_only: true });
    if (!prev?.ok) {
      notify(prev?.error || "Không xác định được workspace hiện tại.");
      return;
    }
    setRulePreviewDlg({ path: prev.path, content: prev.content });
  };

  const handleOpenFile = async (absPath) => {
    if (bridge?.openWorkspaceFile) {
      const ok = await bridge.openWorkspaceFile(absPath);
      if (!ok) {
        await safeCopyText(absPath);
        notify("Đã sao chép đường dẫn tệp.");
      }
      return;
    }
    await safeCopyText(absPath);
    notify(`Đã sao chép: ${absPath}`);
  };

  const handleShutdownHud = () => {
    setConfirmDlg({
      title: "Tắt KenShield Standalone HUD?",
      message: "Đóng tiến trình Web Server nền trên cổng cục bộ.",
      confirmLabel: "Tắt HUD",
      danger: true,
      onConfirm: async () => {
        setConfirmDlg(null);
        try {
          await fetch("/api/shutdown", { method: "POST" });
          notify("Đã gửi lệnh tắt HUD.");
        } catch (_) {}
      },
    });
  };

  return (
    <div className="ks-root">
      <header className="ks-sticky-header">
        <div className="ks-brand">
          <BrandLogo size={20} />
          <div className="ks-brand-text">
            <strong>KenShield</strong>
            <span className={`ks-conn-dot ${connected ? "is-on" : ""}`} title={connected ? "Đã kết nối" : "Đang kết nối..."} />
          </div>
        </div>

        <div className="ks-ttl-meter" title={`TTL 5 phút còn ${fmtTtl(ttl)}`}>
          <div className="ks-ttl-top">
            <span className={`ks-mono ks-ttl-num t-${ttlTone}`}>{fmtTtl(ttl)}</span>
            <span className="ks-muted ks-xs">{cachePct.toFixed(0)}%</span>
          </div>
          <div className="ks-ttl-bar">
            <div className={`ks-ttl-fill bg-${ttlTone}`} style={{ width: `${Math.round(ttlRatio * 100)}%` }} />
          </div>
        </div>

        <div className="ks-head-actions">
          <button
            type="button"
            className={`ks-btn ks-btn-xs ${ctaUrgent ? "ks-btn-danger" : "ks-btn-primary"}`}
            onClick={() => openHandoff(active?.session_id)}
            title="Tạo Smart Handoff cắt lỗ sang phiên mới"
          >
            <Icon name="Sparkles" size={12} />
            <span className="ks-hide-xs">{ctaUrgent ? "Sang phiên mới" : "Handoff"}</span>
          </button>

          <button
            type="button"
            className={`ks-icon-btn ${state?.settings?.auto_follow ? "is-active" : ""}`}
            onClick={toggleAutoFollow}
            title={state?.settings?.auto_follow ? "Đang tự động bám phiên" : "Đang ghim phiên"}
          >
            <Icon name="RefreshCw" size={14} />
          </button>

          <button
            type="button"
            className="ks-icon-btn"
            onClick={() => handleSettingsChange({ sound_enabled: !state?.settings?.sound_enabled })}
            title={state?.settings?.sound_enabled ? "Tắt âm cảnh báo" : "Bật âm cảnh báo"}
          >
            <Icon name={state?.settings?.sound_enabled ? "Volume2" : "VolumeX"} size={14} />
          </button>

          {!isMcp && (
            <button
              id="btnShutdownHud"
              type="button"
              className="ks-icon-btn ks-icon-danger"
              onClick={handleShutdownHud}
              title="Tắt HUD"
            >
              <Icon name="Power" size={14} />
            </button>
          )}
        </div>
      </header>

      {liveSessions.length > 0 && (
        <div className="ks-dock-bar">
          <div className={`ks-dock-strip ${dockExpanded ? "is-expanded" : ""}`}>
            {liveSessions.map((s) => {
              const isAct = s.session_id === active?.session_id;
              const sTtl = Number(s.ttl_remaining_s || 0);
              const dotCls = s.is_running ? "dot-cyan" : sTtl > 60 ? "dot-green" : sTtl > 0 ? "dot-warn" : "dot-muted";
              return (
                <button
                  key={s.session_id}
                  type="button"
                  className={`ks-dock-chip ${isAct ? "is-active" : ""}`}
                  onClick={() => selectSession(s.session_id)}
                  title={`${s.title} (${s.project_name}) · Ctx ${fmtTok(s.current_context)}`}
                >
                  <i className={dotCls} />
                  <span className="ks-dock-title">{s.title}</span>
                  <span className="ks-dock-meta">{sTtl > 0 ? fmtTtl(sTtl) : fmtTok(s.current_context)}</span>
                </button>
              );
            })}
          </div>
          {liveSessions.length > 3 && (
            <button
              type="button"
              className="ks-dock-toggle"
              onClick={() => setDockExpanded((v) => !v)}
              title={dockExpanded ? "Thu gọn" : "Mở rộng danh sách phiên"}
            >
              <Icon name={dockExpanded ? "ChevronDown" : "ChevronRight"} size={13} />
            </button>
          )}
        </div>
      )}

      <nav className="ks-nav" role="tablist" aria-label="KenShield Navigation">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={tab === t.id}
            className={`ks-nav-btn ${tab === t.id ? "is-active" : ""}`}
            onClick={() => setTab(t.id)}
          >
            <Icon name={t.icon} size={14} />
            <span>{t.label}</span>
          </button>
        ))}
      </nav>

      <main className="ks-main">
        {tab === "live" && (
          <LiveTab
            state={state}
            onOpenHandoff={openHandoff}
            onJumpHygiene={() => setTab("sessions")}
            onResetSavings={() =>
              setConfirmDlg({
                title: "Đặt lại bộ đếm Token Tiết Kiệm?",
                message: "Đưa toàn bộ bộ đếm tiết kiệm lũy kế của phiên và lịch sử về 0.",
                confirmLabel: "Đặt lại",
                danger: true,
                onConfirm: async () => {
                  setConfirmDlg(null);
                  const res = await apiPost("/api/reset_savings", {});
                  if (res?.ok) notify("Đã đặt lại bộ đếm tiết kiệm.");
                },
              })
            }
            onOpenFile={handleOpenFile}
          />
        )}

        {tab === "sessions" && (
          <SessionsTab
            state={state}
            onSelectSession={selectSession}
            onChangeScope={(patch) => apiPost("/api/select_session", patch)}
            onOpenHandoff={openHandoff}
            onRenameSession={(s) => setRenameTarget(s)}
            onTagSession={(s) => setTagTarget(s)}
            onDeleteSessions={handleDeleteSessions}
            onRestoreHidden={handleRestoreHidden}
            onExportJson={handleExportJson}
          />
        )}

        {tab === "defense" && (
          <DefenseTab
            state={state}
            initialSection={defenseSec}
            onNotify={notify}
            onGenerateRule={handleGenerateRule}
            onSettingsChange={handleSettingsChange}
          />
        )}

        {tab === "lab" && <LabTab state={state} onNotify={notify} />}
      </main>

      {toast && (
        <div className="ks-toast" role="status">
          {toast}
        </div>
      )}

      <InputDialog
        open={Boolean(renameTarget)}
        title="Đổi tên hiển thị phiên"
        subtitle={renameTarget?.session_id}
        label="Tên gợi nhớ (để trống để khôi phục mặc định)"
        placeholder="VD: Refactor Hook Gate"
        initialValue={renameTarget?.alias || renameTarget?.title || ""}
        onClose={() => setRenameTarget(null)}
        onConfirm={async (val) => {
          const sid = renameTarget?.session_id;
          setRenameTarget(null);
          if (!sid) return;
          const res = await apiPost("/api/rename_session", { session_id: sid, alias: val });
          if (res?.ok) notify("Đã cập nhật tên phiên.");
        }}
      />

      <InputDialog
        open={Boolean(tagTarget)}
        title="Gắn nhãn phiên (Tag)"
        subtitle={tagTarget?.title}
        label="Nhãn ngắn (tối đa 32 ký tự)"
        placeholder="VD: P0, UI, Research"
        initialValue={tagTarget?.tag || ""}
        onClose={() => setTagTarget(null)}
        onConfirm={async (val) => {
          const sid = tagTarget?.session_id;
          setTagTarget(null);
          if (!sid) return;
          const res = await apiPost("/api/session_tag", { session_id: sid, tag: val });
          if (res?.ok) notify("Đã cập nhật nhãn phiên.");
        }}
      />

      <ConfirmDialog
        open={Boolean(confirmDlg)}
        title={confirmDlg?.title || ""}
        message={confirmDlg?.message || ""}
        confirmLabel={confirmDlg?.confirmLabel || "Xác nhận"}
        danger={Boolean(confirmDlg?.danger)}
        onClose={() => setConfirmDlg(null)}
        onConfirm={() => confirmDlg?.onConfirm?.()}
      />

      <ModalDialog
        open={Boolean(handoffDlg)}
        title="Smart Handoff Summary"
        subtitle="Gom Git Diff, Symbols, 1-Hop Impact, Checklist & Negative Memory"
        onClose={() => setHandoffDlg(null)}
        footer={
          <>
            <button type="button" className="ks-btn ks-btn-ghost" onClick={() => setHandoffDlg(null)}>
              Đóng
            </button>
            <button
              type="button"
              className="ks-btn ks-btn-primary"
              disabled={handoffDlg?.claiming}
              onClick={() => confirmHandoffCutloss(false)}
            >
              <Icon name="Copy" size={13} />
              <span>Chốt & Sao chép</span>
            </button>
            {isMcp && bridge?.canSendMessage?.() && (
              <button
                type="button"
                className="ks-btn ks-btn-accent"
                disabled={handoffDlg?.claiming}
                onClick={() => confirmHandoffCutloss(true)}
              >
                <Icon name="Sparkles" size={13} />
                <span>Sang phiên mới</span>
              </button>
            )}
          </>
        }
      >
        <pre className="ks-code-box ks-code-tall">{handoffDlg?.markdown || ""}</pre>
      </ModalDialog>

      <ModalDialog
        open={Boolean(rulePreviewDlg)}
        title="Tạo Rule Chiến Lược Model"
        subtitle={rulePreviewDlg?.path}
        onClose={() => setRulePreviewDlg(null)}
        footer={
          <>
            <button type="button" className="ks-btn ks-btn-ghost" onClick={() => setRulePreviewDlg(null)}>
              Hủy
            </button>
            <button
              type="button"
              className="ks-btn ks-btn-primary"
              onClick={async () => {
                setRulePreviewDlg(null);
                const res = await apiPost("/api/generate_model_rule", { preview_only: false });
                notify(res?.ok ? `Đã tạo rule tại ${res.path}` : res?.error || "Không thể ghi rule.");
              }}
            >
              Ghi vào Workspace
            </button>
          </>
        }
      >
        <pre className="ks-code-box ks-code-tall">{rulePreviewDlg?.content || ""}</pre>
      </ModalDialog>
    </div>
  );
}
