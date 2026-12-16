export const getMcpBridge = () => (typeof window !== "undefined" ? window.__MCP_HUD_BRIDGE__ || null : null);

export async function apiGet(url) {
  const bridge = getMcpBridge();
  if (bridge) {
    return bridge.getApi(url);
  }
  const resp = await fetch(url, { cache: "no-store" });
  return resp.json();
}

export async function apiPost(url, body = {}) {
  const bridge = getMcpBridge();
  if (bridge) {
    return bridge.postApi(url, body);
  }
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return resp.json();
}

export async function safeCopyText(text) {
  const value = String(text ?? "");
  if (!value) return false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch (_) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch (_) {
    return false;
  }
}

export function fmtTok(n) {
  const v = Number(n) || 0;
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (abs >= 10_000) return `${(v / 1_000).toFixed(1)}k`;
  if (abs >= 1_000) return `${(v / 1_000).toFixed(2)}k`;
  return String(Math.round(v));
}

export function fmtExact(n) {
  return (Number(n) || 0).toLocaleString("en-US");
}

export function fmtTtl(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s <= 0) return "0:00";
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

export function fmtSec(sec) {
  const v = Number(sec) || 0;
  if (v < 0.05) return "0s";
  if (v < 10) return `${v.toFixed(1)}s`;
  return `${Math.round(v)}s`;
}

export function fmtClock(ts) {
  const v = Number(ts) || 0;
  if (!v) return "--:--";
  const d = new Date(v * 1000);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

export function fmtAge(ts, nowTs) {
  const v = Number(ts) || 0;
  if (!v) return "--";
  const diff = Math.max(0, (Number(nowTs) || Date.now() / 1000) - v);
  if (diff < 60) return `${Math.round(diff)}s`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
  return `${Math.floor(diff / 86400)}d`;
}

export function playWebAlertChime(level = "warn") {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const tones = level === "critical" ? [880, 660, 880] : level === "expired" ? [520, 390] : [740, 880];
    let t = ctx.currentTime + 0.01;
    for (const freq of tones) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, t);
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.11, t + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.16);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t);
      osc.stop(t + 0.17);
      t += 0.19;
    }
    setTimeout(() => ctx.close().catch(() => {}), 900);
  } catch (_) {}
}

export function mapExternalTab(rawTab) {
  const t = String(rawTab || "").toLowerCase();
  if (t === "projects") return { tab: "sessions", section: "" };
  if (t === "steps") return { tab: "live", section: "steps" };
  if (t === "network") return { tab: "defense", section: "network" };
  if (t === "agent") return { tab: "defense", section: "shields" };
  if (t === "promptlab") return { tab: "lab", section: "" };
  return { tab: "live", section: "" };
}
