import { useMemo, useState } from "preact/hooks";
import { fmtAge, fmtTok, fmtTtl } from "../api.js";
import { Icon } from "../icons.jsx";

export function SessionsTab({
  state,
  onSelectSession,
  onChangeScope,
  onOpenHandoff,
  onRenameSession,
  onTagSession,
  onDeleteSessions,
  onRestoreHidden,
  onExportJson,
}) {
  const [wsFilter, setWsFilter] = useState("");
  const settings = state?.settings || {};
  const sessions = Array.isArray(state?.sessions) ? state.sessions : [];
  const projects = Array.isArray(state?.projects) ? state.projects : [];
  const hygiene = state?.context_hygiene || {};
  const activeSid = state?.active_session?.session_id || "";
  const hiddenCount = Number(state?.hidden_count || 0);
  const nowTs = Number(state?.server_ts || Date.now() / 1000);

  const visibleSessions = useMemo(() => {
    if (!wsFilter) return sessions;
    return sessions.filter((s) => s.project_name === wsFilter);
  }, [sessions, wsFilter]);

  const hygScore = Number(hygiene.score ?? 100);
  const hygTone = hygScore >= 80 ? "green" : hygScore >= 55 ? "warn" : "danger";

  return (
    <div className="ks-stack">
      <section className="ks-card">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="Gauge" size={14} />
            <span>Phân tích Vệ Sinh Ngữ Cảnh (Context Hygiene)</span>
          </div>
          <span className={`ks-badge ks-badge-${hygTone}`}>
            {hygScore}/100 · {hygiene.grade || "CLEAN"}
          </span>
        </div>
        <p className="ks-muted ks-sm">{hygiene.recommendation}</p>
        {Array.isArray(hygiene.reasons) && hygiene.reasons.length > 0 ? (
          <ul className="ks-reason-list">
            {hygiene.reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        ) : (
          <div className="ks-xs ks-muted">Không có dấu hiệu phình ngữ cảnh hoặc rớt cache nghiêm trọng.</div>
        )}
      </section>

      <section className="ks-card">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="FolderGit2" size={14} />
            <span>Phạm vi & Dự án ({projects.length})</span>
          </div>
          <div className="ks-seg">
            {[
              { id: "parallel", label: "Song song" },
              { id: "workspace", label: "Workspace" },
              { id: "session", label: "Phiên đơn" },
            ].map((sc) => (
              <button
                key={sc.id}
                type="button"
                className={`ks-seg-btn ${settings.view_scope === sc.id ? "is-active" : ""}`}
                onClick={() => onChangeScope({ view_scope: sc.id })}
              >
                {sc.label}
              </button>
            ))}
          </div>
        </div>

        <div className="ks-ws-grid">
          <button
            type="button"
            className={`ks-ws-card ${wsFilter === "" ? "is-selected" : ""}`}
            onClick={() => setWsFilter("")}
          >
            <div className="ks-ws-top">
              <strong>Tất cả dự án</strong>
              <span className="ks-badge ks-badge-subtle">{sessions.length}</span>
            </div>
            <div className="ks-xs ks-muted">Hiển thị toàn bộ phiên theo dõi</div>
          </button>

          {projects.map((p) => (
            <button
              key={p.project_name}
              type="button"
              className={`ks-ws-card ${wsFilter === p.project_name ? "is-selected" : ""}`}
              onClick={() => {
                const next = wsFilter === p.project_name ? "" : p.project_name;
                setWsFilter(next);
                if (next && settings.view_scope === "workspace") {
                  onChangeScope({ selected_workspace: next });
                }
              }}
            >
              <div className="ks-ws-top">
                <strong className="ks-truncate">{p.project_name}</strong>
                <span className="ks-badge ks-badge-subtle">{p.session_count}</span>
              </div>
              <div className="ks-xs ks-muted">
                Cache <strong className="t-green">{Number(p.cache_pct || 0).toFixed(0)}%</strong> ·{" "}
                {p.running_count > 0 ? <span className="t-cyan">{p.running_count} chạy</span> : `${p.warm_count || 0} ấm`}
              </div>
            </button>
          ))}
        </div>
      </section>

      <section className="ks-card">
        <div className="ks-card-head ks-wrap">
          <div className="ks-card-title">
            <Icon name="Layers" size={14} />
            <span>Danh sách Phiên ({visibleSessions.length})</span>
          </div>
          <div className="ks-btn-row">
            <button
              type="button"
              className="ks-btn ks-btn-ghost ks-btn-xs"
              onClick={() => onDeleteSessions({ preset: "expired_idle", mode: "hide" })}
              title="Ẩn các phiên đã nguội và không chạy"
            >
              <Icon name="Trash2" size={12} />
              <span>Ẩn phiên nguội</span>
            </button>
            {hiddenCount > 0 && (
              <button type="button" className="ks-btn ks-btn-ghost ks-btn-xs" onClick={onRestoreHidden}>
                <Icon name="RotateCcw" size={12} />
                <span>Hiện lại ({hiddenCount})</span>
              </button>
            )}
          </div>
        </div>

        <div className="ks-session-list">
          {visibleSessions.slice(0, 35).map((s) => {
            const isSel = s.session_id === activeSid;
            const ttl = Number(s.ttl_remaining_s || 0);
            const warmTone = s.is_running ? "cyan" : ttl > 60 ? "green" : ttl > 0 ? "warn" : "subtle";
            return (
              <div key={s.session_id} className={`ks-sess-row ${isSel ? "is-active" : ""}`}>
                <div className="ks-sess-main" onClick={() => onSelectSession(s.session_id)}>
                  <div className="ks-sess-head">
                    <strong className="ks-truncate">{s.title}</strong>
                    {s.tag && <span className="ks-badge ks-badge-cyan">{s.tag}</span>}
                    <span className={`ks-badge ks-badge-${warmTone}`}>
                      {s.is_running ? "Đang chạy" : ttl > 0 ? `TTL ${fmtTtl(ttl)}` : fmtAge(s.file_mtime, nowTs)}
                    </span>
                  </div>
                  <div className="ks-sess-meta">
                    <span>{s.project_name}</span>
                    <span>Ctx {fmtTok(s.current_context)}</span>
                    <span className="t-green">Cache {Number(s.cache_pct || 0).toFixed(0)}%</span>
                    <span>{s.llm_steps || 0} bước</span>
                  </div>
                </div>
                <div className="ks-sess-actions">
                  <button
                    type="button"
                    className="ks-icon-btn"
                    title="Smart Handoff"
                    onClick={() => onOpenHandoff(s.session_id)}
                  >
                    <Icon name="Sparkles" size={14} />
                  </button>
                  <button
                    type="button"
                    className="ks-icon-btn"
                    title="Đổi tên phiên"
                    onClick={() => onRenameSession(s)}
                  >
                    <Icon name="Pencil" size={14} />
                  </button>
                  <button
                    type="button"
                    className="ks-icon-btn"
                    title="Gắn nhãn (Tag)"
                    onClick={() => onTagSession(s)}
                  >
                    <Icon name="Tag" size={14} />
                  </button>
                  <button
                    type="button"
                    className="ks-icon-btn"
                    title="Xuất JSON"
                    onClick={() => onExportJson(s.session_id)}
                  >
                    <Icon name="Download" size={14} />
                  </button>
                  {!s.is_running && (
                    <button
                      type="button"
                      className="ks-icon-btn ks-icon-danger"
                      title="Ẩn phiên này"
                      onClick={() => onDeleteSessions({ session_ids: [s.session_id], mode: "hide" })}
                    >
                      <Icon name="Trash2" size={14} />
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </section>
    </div>
  );
}
