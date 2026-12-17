import {
  App as McpApp,
  McpUiOpenLinkResultSchema,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import { render } from "preact";
import pkg from "./package.json";
import { App } from "./src/App.jsx";

function toFileUri(rawPath) {
  const cleaned = String(rawPath || "").trim().replace(/\\/g, "/");
  if (!cleaned) return "";
  if (cleaned.startsWith("file://")) return cleaned;
  if (/^[a-zA-Z]:\//.test(cleaned)) {
    return `file:///${encodeURI(cleaned)}`;
  }
  return `file://${encodeURI(cleaned.startsWith("/") ? cleaned : `/${cleaned}`)}`;
}

const mcp = new McpApp({ name: "KenShield Defender", version: pkg.version }, {});
const stateListeners = [];
let pendingInitialState = null;

function applyHostTheme(ctx) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

// Register handlers BEFORE connect() so no initial notification is missed.
mcp.ontoolinput = () => {};
mcp.ontoolresult = (result) => {
  const data = result?.structuredContent;
  if (data && typeof data === "object" && data.settings) {
    pendingInitialState = data;
    for (const fn of stateListeners) {
      try {
        fn(data);
      } catch (_) {}
    }
  }
};
mcp.onhostcontextchanged = (ctx) => applyHostTheme(ctx);

const connectPromise = mcp.connect().then(() => {
  applyHostTheme(mcp.getHostContext());
  return mcp.getHostCapabilities();
});

async function callToolStructured(name, args = {}) {
  await connectPromise;
  const res = await mcp.callServerTool({ name, arguments: args });
  return res?.structuredContent ?? {};
}

function parseQuery(url) {
  const qIdx = url.indexOf("?");
  const path = qIdx >= 0 ? url.slice(0, qIdx) : url;
  const params = new URLSearchParams(qIdx >= 0 ? url.slice(qIdx + 1) : "");
  return { path, params };
}

const POST_ROUTE_MAP = {
  "/api/select_session": (body) => callToolStructured("hud_control", { action: "select_session", payload: body }),
  "/api/rename_session": (body) => callToolStructured("hud_control", { action: "rename_session", payload: body }),
  "/api/session_tag": (body) => callToolStructured("hud_control", { action: "session_tag", payload: body }),
  "/api/delete_sessions": (body) => callToolStructured("hud_control", { action: "delete_sessions", payload: body }),
  "/api/restore_hidden_sessions": (body) => callToolStructured("hud_control", { action: "restore_hidden_sessions", payload: body }),
  "/api/settings": (body) => callToolStructured("hud_control", { action: "update_settings", payload: body }),
  "/api/reset_savings": (body) => callToolStructured("hud_control", { action: "reset_savings", payload: body }),
  "/api/test_alert": (body) => callToolStructured("hud_control", { action: "test_alert", payload: body }),
  "/api/keepalive/enable": (body) => callToolStructured("hud_control", { action: "keepalive_enable", payload: { elevate_uac: true, ...body } }),
  "/api/keepalive/restore": (body) => callToolStructured("hud_control", { action: "keepalive_restore", payload: { elevate_uac: true, ...body } }),
  "/api/install_hooks": (body) => callToolStructured("hud_control", { action: "install_hooks", payload: body }),
  "/api/generate_model_rule": (body) => callToolStructured("hud_control", { action: "generate_model_rule", payload: body }),
  "/api/preflight_check": (body) => callToolStructured("hud_preflight", { action: "check", payload: body }),
  "/api/compile_prompt": (body) => callToolStructured("hud_preflight", { action: "compile_prompt", payload: body }),
  "/api/filter_rules": (body) => callToolStructured("hud_preflight", { action: "save_rules", payload: body }),
  "/api/filter_events/clear": (body) => callToolStructured("hud_preflight", { action: "clear_events", payload: body }),
};

window.__MCP_HUD_BRIDGE__ = {
  isMcpApp: true,
  ready: () => connectPromise,
  onStatePush: (fn) => {
    stateListeners.push(fn);
    if (pendingInitialState) fn(pendingInitialState);
  },
  pollState: (includeMiss = false) => callToolStructured("hud_poll_state", { include_miss_reasons: includeMiss }),
  postApi: async (url, body = {}) => {
    const { path } = parseQuery(url);
    const handler = POST_ROUTE_MAP[path];
    if (!handler) return { ok: false, error: `Unsupported route: ${path}` };
    const out = await handler(body);
    if (out?.state) {
      for (const fn of stateListeners) fn(out.state);
    }
    return out;
  },
  getApi: async (url) => {
    const { path, params } = parseQuery(url);
    if (path === "/api/state") return callToolStructured("hud_poll_state", { include_miss_reasons: false });
    if (path === "/api/sessions") return callToolStructured("hud_control", { action: "sessions_summary" });
    if (path === "/api/network_status") return callToolStructured("hud_control", { action: "network_status" });
    if (path === "/api/customizations") return callToolStructured("hud_control", { action: "rescan_customizations" });
    if (path === "/api/filter_rules") return callToolStructured("hud_preflight", { action: "get_rules" });
    if (path === "/api/handoff") {
      return callToolStructured("hud_handoff", {
        session_id: params.get("session_id") || "",
        claim: params.get("claim") === "1",
      });
    }
    if (path === "/api/export_json") {
      return callToolStructured("hud_control", {
        action: "export_json",
        payload: { session_id: params.get("session_id") || "" },
      });
    }
    return { ok: false, error: `Unsupported GET route: ${path}` };
  },
  canSendMessage: () => Boolean(mcp.getHostCapabilities()?.message),
  canUpdateModelContext: () => Boolean(mcp.getHostCapabilities()?.updateModelContext),
  openNewSessionWithHandoff: async (markdown) => {
    await connectPromise;
    const res = await mcp.sendMessage({
      role: "user",
      content: [{ type: "text", text: markdown }],
      _meta: { "com.google.antigravity/message": { target: "new" } },
    });
    const meta = res?._meta?.["com.google.antigravity/message"] || {};
    return { conversationId: meta.conversationId || "", result: res };
  },
  sendPromptToCurrentSession: async (text) => {
    await connectPromise;
    return mcp.sendMessage({
      role: "user",
      content: [{ type: "text", text }],
    });
  },
  attachDiagnosticContext: async (text) => {
    await connectPromise;
    return mcp.updateModelContext({
      content: [{ type: "text", text }],
    });
  },
  openWorkspaceFile: async (absPath) => {
    await connectPromise;
    const uri = toFileUri(absPath);
    if (!uri) return false;
    try {
      const res = await mcp.request(
        {
          method: "com.google.antigravity/toggle-aux-pane",
          params: { tabType: "fileView", uri },
        },
        McpUiOpenLinkResultSchema,
      );
      return !res?.isError;
    } catch (_) {
      return false;
    }
  },
};

const root = document.getElementById("root");
if (root) {
  render(<App />, root);
}
