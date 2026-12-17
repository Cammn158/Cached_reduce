import { useState } from "preact/hooks";
import { apiPost, fmtTok, getMcpBridge, safeCopyText } from "../api.js";
import { Icon } from "../icons.jsx";

export function LabTab({ state, onNotify }) {
  const [draft, setDraft] = useState("");
  const [dietMode, setDietMode] = useState("diff_only");
  const [attachGit, setAttachGit] = useState(true);
  const [attachSymbols, setAttachSymbols] = useState(true);
  const [targetFiles, setTargetFiles] = useState("");
  const [compiled, setCompiled] = useState(null);
  const [busy, setBusy] = useState(false);

  const active = state?.active_session || null;
  const bridge = getMcpBridge();
  const canSend = Boolean(bridge && bridge.canSendMessage?.());

  const runCompile = async () => {
    if (!draft.trim()) {
      onNotify?.("Nhập nháp yêu cầu trước khi biên dịch.");
      return;
    }
    setBusy(true);
    try {
      const files = targetFiles
        .split(/[,\n]/)
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await apiPost("/api/compile_prompt", {
        draft,
        session_id: active?.session_id || "",
        workspace_path: active?.workspace_path || "",
        model_name: active?.current_model || "",
        diet_mode: dietMode,
        attach_git_status: attachGit,
        attach_symbols: attachSymbols,
        target_files: files,
      });
      setCompiled(res);
      if (!res?.ok) onNotify?.(res?.error || "Biên dịch thất bại.");
    } finally {
      setBusy(false);
    }
  };

  const isBlocked = compiled?.preflight_decision === "BLOCK";

  const handleCopy = async () => {
    if (!compiled?.compiled_prompt) return;
    const ok = await safeCopyText(compiled.compiled_prompt);
    onNotify?.(ok ? "Đã sao chép Prompt đã biên dịch." : "Không thể sao chép trong khung sandbox.");
  };

  const handleSend = async (targetNew) => {
    if (!compiled?.compiled_prompt || isBlocked || !bridge) return;
    try {
      if (targetNew) {
        await bridge.openNewSessionWithHandoff(compiled.compiled_prompt);
        onNotify?.("Đã mở phiên mới với Prompt đã tối ưu.");
      } else {
        await bridge.sendPromptToCurrentSession(compiled.compiled_prompt);
        onNotify?.("Đã gửi Prompt vào phiên hiện tại.");
      }
    } catch (err) {
      onNotify?.(`Gửi thất bại: ${err?.message || err}`);
    }
  };

  return (
    <div className="ks-stack">
      <section className="ks-card">
        <div className="ks-card-head">
          <div className="ks-card-title">
            <Icon name="Sparkles" size={14} />
            <span>Prompt Lab (0-LLM Compiler + 1-Hop Graph)</span>
          </div>
          <span className="ks-badge ks-badge-cyan">0 Token</span>
        </div>

        <label className="ks-field">
          <span>Yêu cầu nháp</span>
          <textarea
            className="ks-textarea"
            rows={4}
            placeholder="VD: Sửa bug duplicate-read trên file > 800 dòng và viết unit test..."
            value={draft}
            onInput={(e) => setDraft(e.currentTarget.value)}
          />
        </label>

        <div className="ks-form-grid">
          <label className="ks-field">
            <span>Chế độ Output Diet</span>
            <select className="ks-input" value={dietMode} onChange={(e) => setDietMode(e.currentTarget.value)}>
              <option value="diff_only">Diff Only (Gọn nhất)</option>
              <option value="concise">Concise (Trực diện)</option>
              <option value="plan_first">Plan First (Kế hoạch trước)</option>
              <option value="verify_strict">Verify Strict (Ép test pass)</option>
            </select>
          </label>
          <label className="ks-field">
            <span>Tệp đích tùy chọn (cách nhau dấu phẩy)</span>
            <input
              type="text"
              className="ks-input"
              placeholder="kv_cache_hud/hook_ipc.py"
              value={targetFiles}
              onInput={(e) => setTargetFiles(e.currentTarget.value)}
            />
          </label>
        </div>

        <div className="ks-check-row">
          <label className="ks-check">
            <input type="checkbox" checked={attachGit} onChange={(e) => setAttachGit(e.currentTarget.checked)} />
            <span>Đính kèm Git Branch & Dirty Files</span>
          </label>
          <label className="ks-check">
            <input
              type="checkbox"
              checked={attachSymbols}
              onChange={(e) => setAttachSymbols(e.currentTarget.checked)}
            />
            <span>AST Symbols & Graph Impact</span>
          </label>
        </div>

        <div className="ks-btn-row">
          <button type="button" className="ks-btn ks-btn-primary" disabled={busy} onClick={runCompile}>
            <Icon name="Zap" size={14} />
            <span>{busy ? "Đang biên dịch..." : "Biên dịch Prompt"}</span>
          </button>
        </div>
      </section>

      {compiled && (compiled.ok || isBlocked) && (
        <section className="ks-card">
          <div className="ks-card-head ks-wrap">
            <div className="ks-card-title">
              <Icon name="FileCode2" size={14} />
              <span>Kết quả Biên dịch</span>
            </div>
            <span
              className={`ks-badge ${
                isBlocked ? "ks-badge-danger" : compiled.preflight_decision === "WARN" ? "ks-badge-warn" : "ks-badge-green"
              }`}
            >
              DLP: {compiled.preflight_decision}
            </span>
          </div>

          <div className="ks-inline-metrics">
            <span>Prompt: <strong>~{fmtTok(compiled.est_prompt_tokens)} tok</strong></span>
            <span>Giữ phiên này: <strong className={compiled.cold_cache_risk ? "t-danger" : ""}>~{fmtTok(compiled.predicted_fresh_same_session)}</strong></span>
            <span>Sang phiên mới: <strong className="t-green">~{fmtTok(compiled.predicted_fresh_new_session)}</strong></span>
          </div>

          {isBlocked && (
            <div className="ks-callout ks-callout-danger">
              <Icon name="ShieldAlert" size={15} />
              <div className="ks-callout-body">
                <strong>Đã khóa xuất & gửi vì vi phạm Preflight DLP.</strong>
                <p>Hãy gỡ bỏ bí mật/từ khóa bị cấm rồi biên dịch lại.</p>
              </div>
            </div>
          )}

          {(compiled.compiled_prompt || compiled.masked_preview) && (
            <pre className="ks-code-box">{compiled.compiled_prompt || compiled.masked_preview}</pre>
          )}

          <div className="ks-btn-row ks-wrap">
            <button
              type="button"
              className="ks-btn ks-btn-ghost ks-btn-sm"
              disabled={isBlocked || !compiled.compiled_prompt}
              onClick={handleCopy}
            >
              <Icon name="Copy" size={13} />
              <span>Sao chép</span>
            </button>
            {canSend && (
              <>
                <button
                  type="button"
                  className="ks-btn ks-btn-primary ks-btn-sm"
                  disabled={isBlocked}
                  onClick={() => handleSend(false)}
                >
                  <Icon name="Send" size={13} />
                  <span>Gửi phiên này</span>
                </button>
                <button
                  type="button"
                  className="ks-btn ks-btn-accent ks-btn-sm"
                  disabled={isBlocked}
                  onClick={() => handleSend(true)}
                >
                  <Icon name="Sparkles" size={13} />
                  <span>Gửi phiên mới</span>
                </button>
              </>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
