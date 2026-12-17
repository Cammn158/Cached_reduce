from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .ast_reader import code_outline, read_symbol
from .code_graph import query_graph_impact, render_graph_map
from .config import project_root_dir
from .customization_scanner import (
    install_or_toggle_hud_hooks,
    render_model_strategy_rule,
    write_workspace_model_strategy_rule,
)
from .handoff_builder import build_handoff_prompt
from .hook_ipc import resolve_data_dir
from .network_tuner import apply_keepalive_15s, restore_keepalive_default
from .preflight_filter import is_sensitive_file_path
from .prompt_compiler import compile_prompt
from .server import HudEngine

APP_URI = "ui://kv-cache-hud/app.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_AST_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for AST reads


def _compact_state_for_mcp(state: Dict[str, Any], max_steps: int = 180, max_sessions: int = 60) -> Dict[str, Any]:
    """Keep CallToolResult well below the 1 MiB trajectory/RPC limit."""
    out = dict(state)
    steps = state.get("steps")
    if isinstance(steps, list) and len(steps) > max_steps:
        out["steps"] = steps[-max_steps:]
    sessions = state.get("sessions")
    if isinstance(sessions, list) and len(sessions) > max_sessions:
        out["sessions"] = sessions[:max_sessions]
    return out


def _resolve_app_html_path(explicit: Optional[Path] = None) -> Optional[Path]:
    candidates: List[Path] = []
    env_html = os.environ.get("HUD_APP_HTML", "").strip()
    if env_html:
        candidates.append(Path(env_html))
    if explicit is not None:
        candidates.append(explicit)
    plugin_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if plugin_root:
        candidates.append(Path(plugin_root) / "ui" / "app.html")
    root = project_root_dir()
    candidates.extend(
        [
            root / "ui" / "app.html",
            root.parent / "ui" / "app.html",
            root / "ui_mcp" / "dist" / "app.html",
            root / "plugin" / "ui" / "app.html",
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


class KvCacheMcpAppServer:
    def __init__(
        self,
        engine: HudEngine,
        app_html_path: Optional[Path] = None,
        allowed_roots: Optional[List[Path]] = None,
    ) -> None:
        self.engine = engine
        self.app_html_path = app_html_path
        self._allowed_roots: List[Path] = [Path(p).resolve() for p in (allowed_roots or [])]
        self.last_ui_activity_ts: float = 0.0

    def _active_workspace_roots(self) -> List[Path]:
        roots: List[Path] = list(self._allowed_roots)
        seen = {str(p).lower() for p in roots}

        def _add(raw: Any) -> None:
            s = str(raw or "").strip()
            if not s:
                return
            try:
                p = Path(s).resolve()
            except OSError:
                return
            if p.is_dir() and str(p).lower() not in seen:
                seen.add(str(p).lower())
                roots.append(p)

        for ledger in self.engine.transcript.sessions.values():
            _add(ledger.workspace_path)
        for ws in self.engine.hook_tailer.workspace_by_sid.values():
            _add(ws)
        _add(self.engine.settings.selected_workspace)
        return roots

    def _is_within_workspaces(self, target: Path) -> bool:
        roots = self._active_workspace_roots()
        if not roots:
            return False
        try:
            resolved = target.resolve()
        except OSError:
            return False
        for ws in roots:
            try:
                if resolved.is_relative_to(ws):
                    return True
            except ValueError:
                continue
        return False

    def _validate_ast_read_path(self, raw_path: str) -> Tuple[Optional[Path], str]:
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return None, "Missing required argument: path"
        if is_sensitive_file_path(cleaned):
            return None, f"Access denied: sensitive file path blocked ({Path(cleaned).name})."
        try:
            resolved = Path(cleaned).resolve()
        except OSError as exc:
            return None, f"Invalid path: {exc}"
        if is_sensitive_file_path(str(resolved)):
            return None, f"Access denied: sensitive file target blocked ({resolved.name})."
        if not self._is_within_workspaces(resolved):
            return None, "Access denied: path is outside active workspace roots."
        if not resolved.is_file():
            return None, f"File not found: {resolved.name}"
        try:
            size = resolved.stat().st_size
        except OSError as exc:
            return None, f"Cannot stat file: {exc}"
        if size > MAX_AST_FILE_BYTES:
            return None, f"File exceeds {MAX_AST_FILE_BYTES // (1024 * 1024)} MiB AST read limit ({size:,} bytes)."
        return resolved, ""

    def _ensure_state(self) -> Dict[str, Any]:
        if not self.engine._latest_state:
            self.engine.tick_once(force_all=True)
        return self.engine._latest_state

    def list_tools(self) -> List[Dict[str, Any]]:
        pane_meta = {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "KenShield Defender"},
                    {"type": "global", "title": "KenShield Defender"},
                ]
            },
        }
        app_only_meta = {"ui": {"visibility": ["app"]}}

        return [
            {
                "name": "open_hud",
                "title": "KenShield Defender",
                "description": (
                    "Open the interactive KenShield Defender HUD (KV Cache, TTL 5m, Output Diet, "
                    "Shadow Tax Audit, Spend Cap & Smart Handoff) in the side pane or sidebar. "
                    "All arguments are optional."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tab": {
                            "type": "string",
                            "enum": ["overview", "projects", "steps", "network", "agent", "promptlab"],
                            "description": "Optional initial tab to focus.",
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["parallel", "workspace", "session"],
                            "description": "Optional view scope.",
                        },
                        "session_id": {
                            "type": "string",
                            "description": "Optional session ID to inspect.",
                        },
                    },
                },
                "_meta": pane_meta,
            },
            {
                "name": "get_cache_health",
                "title": "Get KV Cache Health",
                "description": (
                    "Return a compact KV Cache & Quota health snapshot (context size, cache hit %, "
                    "TTL remaining, cache misses, bloat steps, and recommended action) for the active or specified session."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "description": "Optional session ID (defaults to active session).",
                        },
                        "include_handoff_hint": {
                            "type": "boolean",
                            "description": "Include Smart Handoff markdown when TTL expired or context is large.",
                        },
                    },
                },
            },
            {
                "name": "code_outline",
                "title": "Code Outline",
                "description": (
                    "Return a compact symbol outline (classes, functions, structs, headings + line ranges) "
                    "to avoid reading full large files into context."
                ),
                "inputSchema": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Absolute path to source file."},
                        "max_symbols": {"type": "integer", "description": "Max symbols to list (default 100)."},
                    },
                },
            },
            {
                "name": "read_symbol",
                "title": "Read Code Symbol",
                "description": (
                    "Read a single function, method, or class body (+ top imports) from a file by name "
                    "for token-efficient semantic inspection."
                ),
                "inputSchema": {
                    "type": "object",
                    "required": ["path", "symbol"],
                    "properties": {
                        "path": {"type": "string", "description": "Absolute path to source file."},
                        "symbol": {"type": "string", "description": "Symbol or Class.method name."},
                        "include_imports": {"type": "boolean", "description": "Include top imports (default true)."},
                        "max_lines": {"type": "integer", "description": "Max body lines (default 220)."},
                    },
                },
            },
            {
                "name": "graph_map",
                "title": "Code Graph Map (0-LLM)",
                "description": (
                    "Return a compact local AST architecture map (module clusters + top god nodes) "
                    "using cached 0-LLM indexing."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_path": {"type": "string", "description": "Optional workspace path (defaults to active)."},
                        "max_nodes": {"type": "integer", "description": "Max god nodes to return (default 10)."},
                    },
                },
            },
            {
                "name": "graph_impact",
                "title": "Code Graph Impact (0-LLM)",
                "description": (
                    "Trace callers, dependent modules (blast radius), dependencies, and related tests "
                    "for a file or symbol without grepping the whole repo."
                ),
                "inputSchema": {
                    "type": "object",
                    "required": ["target"],
                    "properties": {
                        "target": {"type": "string", "description": "File path, filename, or symbol/Class.method name."},
                        "workspace_path": {"type": "string", "description": "Optional workspace path (defaults to active)."},
                        "max_hops": {"type": "integer", "description": "Max dependency hops (1-3, default 2)."},
                    },
                },
            },
            {
                "name": "hud_poll_state",
                "title": "Poll HUD State",
                "description": "Fetch live HUD telemetry snapshot for the MCP App UI.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_miss_reasons": {"type": "boolean"},
                    },
                },
                "_meta": app_only_meta,
            },
            {
                "name": "hud_control",
                "title": "HUD Control Action",
                "description": "Execute UI state updates, session actions, settings, network keep-alive, or rule generation.",
                "inputSchema": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string"},
                        "payload": {"type": "object"},
                    },
                },
                "_meta": app_only_meta,
            },
            {
                "name": "hud_handoff",
                "title": "Build Smart Handoff",
                "description": "Generate compact Smart Handoff summary and optionally claim cut-loss savings.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "claim": {"type": "boolean"},
                    },
                },
                "_meta": app_only_meta,
            },
            {
                "name": "hud_preflight",
                "title": "HUD Preflight Guard",
                "description": "Evaluate prompt text, manage filter & Bloat Shield rules, or clear audit events.",
                "inputSchema": {
                    "type": "object",
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string"},
                        "payload": {"type": "object"},
                    },
                },
                "_meta": app_only_meta,
            },
        ]

    def list_resources(self) -> List[Dict[str, Any]]:
        return [
            {
                "uri": APP_URI,
                "name": "KenShield Defender App",
                "description": "Interactive KenShield Defender: KV Cache, Output Diet, Shadow Tax & Quota Shield",
                "mimeType": APP_MIME,
                "_meta": {"ui": {"prefersBorder": False}},
            }
        ]

    def read_resource(self, uri: str) -> Dict[str, Any]:
        if uri != APP_URI:
            raise ValueError(f"Unknown resource URI: {uri}")
        html_path = _resolve_app_html_path(self.app_html_path)
        if html_path is None:
            raise FileNotFoundError(
                "Bundled MCP App HTML (ui/app.html) not found. Run build_ui / install_plugin first."
            )
        html = html_path.read_text(encoding="utf-8")
        return {
            "contents": [
                {
                    "uri": APP_URI,
                    "mimeType": APP_MIME,
                    "text": html,
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ]
        }

    def _tool_result(self, text: str, structured: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
        res: Dict[str, Any] = {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
        }
        if is_error:
            res["isError"] = True
        return res

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}

        if name == "open_hud":
            return self._handle_open_hud(args)
        if name == "get_cache_health":
            return self._handle_get_cache_health(args)
        if name == "code_outline":
            return self._handle_code_outline(args)
        if name == "read_symbol":
            return self._handle_read_symbol(args)
        if name == "graph_map":
            return self._handle_graph_map(args)
        if name == "graph_impact":
            return self._handle_graph_impact(args)
        if name == "hud_poll_state":
            return self._handle_poll_state(args)
        if name == "hud_control":
            return self._handle_control(args)
        if name == "hud_handoff":
            return self._handle_handoff(args)
        if name == "hud_preflight":
            return self._handle_preflight(args)
        return self._tool_result(f"Unknown tool: {name}", {"ok": False, "error": f"Unknown tool: {name}"}, is_error=True)

    def _handle_open_hud(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.engine._tick_lock:
            changed = False
            scope = str(args.get("scope") or "").strip()
            if scope in ("parallel", "workspace", "session"):
                self.engine.settings.view_scope = scope
                changed = True
            sid = str(args.get("session_id") or "").strip()
            if sid:
                self.engine.settings.pinned_session_id = sid
                self.engine.settings.auto_follow = False
                self.engine.settings.view_scope = "session"
                changed = True
            if changed:
                self.engine.save_settings()
                state, _ = self.engine.tick_once(force_all=False)
            else:
                state = self._ensure_state()

            compact = _compact_state_for_mcp(state)
            compact["miss_reasons_summary"] = self.engine.build_miss_reasons_summary()
            tab = str(args.get("tab") or "").strip()
            if tab in ("overview", "projects", "steps", "network", "agent", "promptlab"):
                compact["initial_tab"] = tab

            active = state.get("active_session") or {}
            scope_sum = state.get("scope_summary") or {}
            summary = (
                f"KenShield Defender opened | scope={self.engine.settings.view_scope} | "
                f"active={active.get('title') or 'none'} | ctx={active.get('current_context', 0):,} tok | "
                f"cache={active.get('cache_pct', 0)}% | ttl={active.get('ttl_remaining_s', 0)}s | "
                f"warm_sessions={scope_sum.get('warm_count', 0)}"
            )
            return self._tool_result(summary, compact)

    def _handle_get_cache_health(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.engine._tick_lock:
            state = self._ensure_state()
            sid = str(args.get("session_id") or "").strip()
            ledger = self.engine.transcript.sessions.get(sid) if sid else self.engine._active_ledger()
            if ledger is None:
                return self._tool_result(
                    "No active Antigravity session detected yet.",
                    {"ok": False, "error": "No active session"},
                )

            sessions = state.get("sessions") or []
            summary_row = next((s for s in sessions if s.get("session_id") == ledger.session_id), None) or {}
            ctx = int(summary_row.get("current_context", 0))
            ttl = float(summary_row.get("ttl_remaining_s", 0.0))
            cache_pct = float(summary_row.get("cache_pct", 0.0))
            miss_count = int(summary_row.get("cache_miss_count", ledger.cache_miss_count))
            bloat_steps = sum(1 for st in ledger.steps if st.is_bloat)
            guard_min_tokens = max(
                10_000,
                min(
                    int(self.engine.settings.auto_guard_tokens or 50_000),
                    int(self.engine.preflight.config.cold_cache_min_tokens or 80_000),
                ),
            )

            if ttl <= 0.0 and ctx >= guard_min_tokens:
                action = "HANDOFF_NOW"
            elif 0.0 < ttl <= 60.0 and ctx >= guard_min_tokens:
                action = "KEEP_WARM_SOON"
            elif bloat_steps >= 2:
                action = "WATCH_BLOAT"
            else:
                action = "HEALTHY"

            preflight_state = state.get("preflight") or {}
            shadow_tax = (state.get("customizations") or {}).get("shadow_tax") or {}
            hygiene = state.get("context_hygiene") or {}
            data: Dict[str, Any] = {
                "ok": True,
                "session_id": ledger.session_id,
                "title": summary_row.get("title") or ledger.title or ledger.session_id[:12],
                "model": summary_row.get("current_model") or ledger.current_model,
                "context_tokens": ctx,
                "cache_pct": cache_pct,
                "total_fresh_input": ledger.total_fresh_input,
                "total_cache_read": ledger.total_cache_read,
                "llm_steps": len(ledger.steps),
                "miss_count": miss_count,
                "bloat_steps": bloat_steps,
                "ttl_remaining_s": round(ttl, 1),
                "recommended_action": action,
                "hygiene_score": int(hygiene.get("score", 100)),
                "hygiene_grade": str(hygiene.get("grade") or "CLEAN"),
                "rot_warning": bool(hygiene.get("rot_warning", False)),
                "tier_headline": str((state.get("tier_advisor") or {}).get("headline") or ""),
                "bloat_shield_interventions": int(preflight_state.get("bloat_shield_count", 0)),
                "cold_cache_blocks": int(preflight_state.get("cold_cache_blocks_count", 0)),
                "doom_loop_breaks": int(preflight_state.get("doom_loop_breaks_count", 0)),
                "dup_read_blocks": int(preflight_state.get("dup_read_blocks_count", 0)),
                "dup_read_saved_tokens": int(preflight_state.get("dup_read_saved_tokens", 0)),
                "cmd_diet_saved_tokens": int(preflight_state.get("cmd_diet_saved_tokens", 0)),
                "spend_cap_hits": int(preflight_state.get("spend_cap_hits_count", 0)),
                "unverified_edit_stops": int(preflight_state.get("unverified_edit_stops_count", 0)),
                "shadow_tax_tokens": int(shadow_tax.get("total_shadow_tax_tokens", 0)),
                "median_warm_fresh_per_step": int((state.get("analytics") or {}).get("median_warm_fresh_per_step", 0)),
            }
            if bool(args.get("include_handoff_hint", False)) and (action == "HANDOFF_NOW" or ctx >= self.engine.preflight.config.cold_cache_min_tokens):
                alias = self.engine.settings.session_aliases.get(ledger.session_id, "")
                data["handoff_markdown"] = build_handoff_prompt(
                    ledger, alias=alias, hygiene=hygiene, data_dir=self.engine.data_dir
                )

            text = (
                f"[{data['title']}] model={data['model']} | ctx={ctx:,} tok | cache={cache_pct}% | "
                f"TTL={ttl:.0f}s | misses={miss_count} | bloat_steps={bloat_steps} | action={action}"
            )
            return self._tool_result(text, data)

    def _handle_code_outline(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        target, err = self._validate_ast_read_path(raw_path)
        if target is None:
            return self._tool_result(err, {"ok": False, "error": err}, is_error=True)
        max_symbols = int(args.get("max_symbols") or 100)
        res = code_outline(target, max_symbols=max(1, min(max_symbols, 400)))
        if not res.get("ok"):
            return self._tool_result(str(res.get("error") or "Outline failed"), res, is_error=True)
        return self._tool_result(str(res["text"]), {k: v for k, v in res.items() if k != "text"})

    def _handle_read_symbol(self, args: Dict[str, Any]) -> Dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        symbol = str(args.get("symbol") or "").strip()
        if not raw_path or not symbol:
            return self._tool_result(
                "Missing required arguments: path and symbol",
                {"ok": False, "error": "Missing path or symbol"},
                is_error=True,
            )
        target, err = self._validate_ast_read_path(raw_path)
        if target is None:
            return self._tool_result(err, {"ok": False, "error": err}, is_error=True)
        include_imports = bool(args.get("include_imports", True))
        max_lines = int(args.get("max_lines") or 220)
        res = read_symbol(
            target,
            symbol=symbol,
            include_imports=include_imports,
            max_lines=max(10, min(max_lines, 600)),
        )
        if not res.get("ok"):
            return self._tool_result(str(res.get("error") or "Read symbol failed"), res, is_error=True)
        return self._tool_result(str(res["text"]), {k: v for k, v in res.items() if k != "text"})

    def _resolve_graph_workspace(self, args: Dict[str, Any]) -> Optional[Path]:
        raw_ws = str(args.get("workspace_path") or "").strip()
        if raw_ws:
            p = Path(raw_ws)
            return p if p.is_dir() else None
        return self.engine._resolve_active_workspace_path(self.engine._active_ledger())

    def _handle_graph_map(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = self._resolve_graph_workspace(args)
        if ws is None:
            return self._tool_result("Workspace path not found.", {"ok": False, "error": "Workspace not found"}, is_error=True)
        max_nodes = max(3, min(int(args.get("max_nodes") or 10), 25))
        res = render_graph_map(ws, data_dir=self.engine.data_dir, max_nodes=max_nodes)
        if not res.get("ok"):
            return self._tool_result(str(res.get("error") or "Graph map failed"), res, is_error=True)
        return self._tool_result(str(res["text"]), {k: v for k, v in res.items() if k != "text"})

    def _handle_graph_impact(self, args: Dict[str, Any]) -> Dict[str, Any]:
        target = str(args.get("target") or "").strip()
        if not target:
            return self._tool_result("Missing required argument: target", {"ok": False, "error": "Missing target"}, is_error=True)
        ws = self._resolve_graph_workspace(args)
        if ws is None:
            p = Path(target)
            if p.is_absolute() and p.parent.is_dir():
                ws = p.parent
            else:
                return self._tool_result("Workspace path not found.", {"ok": False, "error": "Workspace not found"}, is_error=True)
        max_hops = max(1, min(int(args.get("max_hops") or 2), 3))
        res = query_graph_impact(ws, target=target, data_dir=self.engine.data_dir, max_hops=max_hops)
        if not res.get("ok"):
            return self._tool_result(str(res.get("error") or "Graph impact failed"), res, is_error=True)
        return self._tool_result(str(res["text"]), {k: v for k, v in res.items() if k != "text"})

    def _handle_poll_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.last_ui_activity_ts = time.monotonic()
        with self.engine._tick_lock:
            state = self._ensure_state()
            compact = _compact_state_for_mcp(state)
            if bool(args.get("include_miss_reasons", False)):
                compact["miss_reasons_summary"] = self.engine.build_miss_reasons_summary()
            return self._tool_result("ok", compact)

    def _handle_handoff(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.engine._tick_lock:
            sid = str(args.get("session_id") or "").strip()
            claim = bool(args.get("claim", False))
            ledger = self.engine.transcript.sessions.get(sid) if sid else self.engine._active_ledger()
            alias = self.engine.settings.session_aliases.get(ledger.session_id, "") if ledger else ""
            state = self._ensure_state()
            active_sess = state.get("active_session") or {}
            hyg = state.get("context_hygiene") if (ledger and active_sess.get("session_id") == ledger.session_id) else None
            md = build_handoff_prompt(ledger, alias=alias, hygiene=hyg, data_dir=self.engine.data_dir)
            shadow_tax = int(((state.get("customizations") or {}).get("shadow_tax") or {}).get("total_shadow_tax_tokens", 0))
            modeled = 0
            claimed = 0
            if ledger is not None:
                modeled = self.engine.savings.record_handoff_rescue(
                    ledger,
                    md,
                    time.time(),
                    self.engine.settings.ttl_seconds,
                    self.engine.settings,
                    shadow_tax_tokens=shadow_tax,
                    confirmed=claim,
                )
                if claim and modeled > 0:
                    claimed = modeled
                    self.engine.save_settings()
                    self.engine.tick_once(force_all=False)
            res = {
                "ok": ledger is not None,
                "session_id": ledger.session_id if ledger else "",
                "workspace_path": ledger.workspace_path if ledger else "",
                "markdown": md,
                "claimed_saved_tokens": claimed,
                "modeled_saved_tokens": modeled,
                "shadow_tax_tokens": shadow_tax,
            }
            return self._tool_result("handoff", res)

    def _handle_preflight(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.engine._tick_lock:
            return self._handle_preflight_unlocked(args)

    def _handle_preflight_unlocked(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action") or "").strip()
        data = args.get("payload") if isinstance(args.get("payload"), dict) else {}

        if action == "check":
            res = self.engine.preflight.evaluate(
                str(data.get("text") or ""),
                model_name=str(data.get("model_name") or ""),
                source=str(data.get("source") or "mcp_sandbox"),
                record_event=bool(data.get("record_event", True)),
            )
            return self._tool_result("preflight_check", {"ok": True, **res})
        if action == "get_rules":
            return self._tool_result(
                "filter_rules",
                {
                    "ok": True,
                    "config": asdict(self.engine.preflight.config),
                    "recent_events": self.engine.preflight.recent_events(limit=30),
                },
            )
        if action == "save_rules":
            disabling_security = (
                ("master_enabled" in data and not bool(data["master_enabled"]))
                or ("block_secrets" in data and not bool(data["block_secrets"]))
                or ("block_aup_hard" in data and not bool(data["block_aup_hard"]))
            )
            if disabling_security and not bool(data.get("confirm_disable_security", False)):
                return self._tool_result(
                    "Disabling core security/DLP shields requires confirm_disable_security=True.",
                    {"ok": False, "error": "Disabling core security/DLP shields requires explicit confirmation."},
                    is_error=True,
                )
            cfg = self.engine.preflight.save_config(data)
            self.engine._rules_mtime = self.engine._stat_mtime_ns(self.engine.preflight.config_path)
            self.engine.tick_once(force_all=False)
            return self._tool_result("saved", {"ok": True, "config": asdict(cfg)})
        if action == "compile_prompt":
            state = self._ensure_state()
            sid = str(data.get("session_id") or "").strip()
            ledger = self.engine.transcript.sessions.get(sid) if sid else self.engine._active_ledger()
            fsm_ttl = float((state.get("fsm") or {}).get("ttl_remaining_s", 0.0))
            if ledger is not None:
                s_row = next((s for s in (state.get("sessions") or []) if s.get("session_id") == ledger.session_id), None)
                if s_row is not None:
                    fsm_ttl = float(s_row.get("ttl_remaining_s", fsm_ttl))
            shadow_tax = int(((state.get("customizations") or {}).get("shadow_tax") or {}).get("total_shadow_tax_tokens", 0))
            raw_targets = data.get("target_files")
            tfiles = [str(x) for x in raw_targets] if isinstance(raw_targets, list) else None
            res = compile_prompt(
                draft=str(data.get("draft") or ""),
                preflight=self.engine.preflight,
                ledger=ledger,
                workspace_path=str(data.get("workspace_path") or ""),
                model_name=str(data.get("model_name") or ""),
                ttl_remaining_s=fsm_ttl,
                attach_git_status=bool(data.get("attach_git_status", True)),
                attach_symbols=bool(data.get("attach_symbols", True)),
                diet_mode=str(data.get("diet_mode") or "diff_only"),
                target_files=tfiles,
                data_dir=self.engine.data_dir,
                shadow_tax_tokens=shadow_tax,
            )
            return self._tool_result("compile_prompt", res)
        if action == "clear_events":
            self.engine.preflight.clear_events()
            self.engine.tick_once(force_all=False)
            return self._tool_result("cleared", {"ok": True})
        return self._tool_result(f"Unknown preflight action: {action}", {"ok": False}, is_error=True)

    def _handle_control(self, args: Dict[str, Any]) -> Dict[str, Any]:
        with self.engine._tick_lock:
            return self._handle_control_unlocked(args)

    def _handle_control_unlocked(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.last_ui_activity_ts = time.monotonic()
        action = str(args.get("action") or "").strip()
        data = args.get("payload") if isinstance(args.get("payload"), dict) else {}

        if action == "select_session":
            if "auto_follow" in data:
                self.engine.settings.auto_follow = bool(data["auto_follow"])
            if "session_id" in data and data["session_id"]:
                self.engine.settings.pinned_session_id = str(data["session_id"])
                if "auto_follow" not in data:
                    self.engine.settings.auto_follow = False
            if "environment" in data and data["environment"] in ("windows", "wsl2"):
                self.engine.settings.environment = str(data["environment"])
            if "wsl_distro" in data and data["wsl_distro"]:
                self.engine.settings.wsl_distro = str(data["wsl_distro"])
            if "view_scope" in data and data["view_scope"] in ("parallel", "workspace", "session"):
                self.engine.settings.view_scope = str(data["view_scope"])
            if "parallel_window" in data and data["parallel_window"] in ("active", "today", "all"):
                self.engine.settings.parallel_window = str(data["parallel_window"])
            if "selected_workspace" in data:
                self.engine.settings.selected_workspace = str(data["selected_workspace"] or "")
            if "include_subagents" in data:
                self.engine.settings.include_subagents = bool(data["include_subagents"])
            self.engine.save_settings()
            state, _ = self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {"ok": True, "state": _compact_state_for_mcp(state)})

        if action == "rename_session":
            sid = str(data.get("session_id") or "").strip()
            alias = str(data.get("alias") or "").strip()
            if sid:
                if alias:
                    self.engine.settings.session_aliases[sid] = alias
                else:
                    self.engine.settings.session_aliases.pop(sid, None)
                self.engine.save_settings()
                self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {"ok": True})

        if action == "session_tag":
            sid = str(data.get("session_id") or "").strip()
            tag = str(data.get("tag") or "").strip()
            if sid:
                if tag:
                    self.engine.settings.session_tags[sid] = tag[:32]
                else:
                    self.engine.settings.session_tags.pop(sid, None)
                self.engine.save_settings()
                self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {"ok": True})

        if action == "delete_sessions":
            mode = str(data.get("mode") or "hide").strip()
            if mode not in ("hide", "purge_disk"):
                return self._tool_result("invalid_mode", {"ok": False, "error": "Chế độ xóa không hợp lệ."}, is_error=True)
            if mode == "purge_disk" and not bool(data.get("confirm", False)):
                return self._tool_result(
                    "purge_disk requires explicit confirm=True.",
                    {"ok": False, "error": "Thao tác purge_disk yêu cầu confirm=True."},
                    is_error=True,
                )
            preset = str(data.get("preset") or "").strip()
            if preset:
                target_ids = self.engine.select_preset_session_ids(preset, time.time())
            else:
                raw_ids = data.get("session_ids") or []
                if not isinstance(raw_ids, list):
                    return self._tool_result("invalid_ids", {"ok": False, "error": "session_ids phải là danh sách."}, is_error=True)
                target_ids = [
                    str(x).strip()
                    for x in raw_ids[:100]
                    if isinstance(x, str) and str(x).strip() and "/" not in x and "\\" not in x and ".." not in x
                ]
            if mode == "purge_disk":
                res = self.engine.transcript.purge_sessions_disk(target_ids)
            else:
                res = self.engine.transcript.hide_sessions(target_ids)
            deleted_ids = list(res.get("deleted_ids") or [])
            self.engine.settings.hidden_session_ids = sorted(self.engine.transcript.hidden_sessions)
            for sid in deleted_ids:
                self.engine.fsm.states.pop(sid, None)
                if self.engine.settings.pinned_session_id == sid:
                    self.engine.settings.pinned_session_id = ""
                    self.engine.settings.auto_follow = True
                if mode == "purge_disk":
                    self.engine.settings.session_aliases.pop(sid, None)
                    self.engine.settings.session_tags.pop(sid, None)
            self.engine.save_settings()
            self.engine.tick_once(force_all=True)
            out_res = {
                "ok": True,
                "mode": mode,
                "deleted_ids": deleted_ids,
                "skipped_running": list(res.get("skipped_running") or []),
                "errors": list(res.get("errors") or []),
                "hidden_count": len(self.engine.transcript.hidden_sessions),
            }
            return self._tool_result("deleted", out_res)

        if action == "restore_hidden_sessions":
            raw_ids = data.get("session_ids")
            ids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else None
            restored_ids = self.engine.transcript.restore_hidden_sessions(ids)
            self.engine.settings.hidden_session_ids = sorted(self.engine.transcript.hidden_sessions)
            self.engine.save_settings()
            self.engine.tick_once(force_all=True)
            return self._tool_result(
                "restored",
                {
                    "ok": True,
                    "restored_ids": restored_ids,
                    "restored_count": len(restored_ids),
                    "hidden_count": len(self.engine.transcript.hidden_sessions),
                },
            )

        if action == "update_settings":
            if "sound_enabled" in data:
                self.engine.settings.sound_enabled = bool(data["sound_enabled"])
            if "toast_enabled" in data:
                self.engine.settings.toast_enabled = bool(data["toast_enabled"])
            if "guard_mode" in data and data["guard_mode"] in ("auto", "on", "off"):
                self.engine.settings.guard_mode = str(data["guard_mode"])
            if "auto_guard_tokens" in data:
                val = int(data["auto_guard_tokens"])
                self.engine.settings.auto_guard_tokens = max(1000, min(val, 2_000_000))
            self.engine.save_settings()
            state, _ = self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {"ok": True, "settings": state["settings"], "guardian": state["guardian"]})

        if action == "reset_savings":
            self.engine.savings.reset(time.time(), self.engine.settings)
            self.engine.save_settings()
            state, _ = self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {"ok": True, "savings": state["savings"]})

        if action == "test_alert":
            res = self.engine.guardian.trigger_test_alert(time.time(), self.engine.settings)
            return self._tool_result("ok", {"ok": True, **res})

        if action == "network_status":
            ka = self.engine.refresh_keepalive_cache()
            return self._tool_result("ok", {"ok": True, "keepalive": ka, "network": self.engine._latest_state.get("network", {})})

        if action == "keepalive_enable":
            if not bool(data.get("confirm", False)):
                return self._tool_result(
                    "keepalive_enable requires explicit confirm=True.",
                    {"ok": False, "error": "Thay đổi Registry HKLM yêu cầu confirm=True."},
                    is_error=True,
                )
            elevate = bool(data.get("elevate_uac", True))
            res = apply_keepalive_15s(elevate_uac=elevate, data_dir=self.engine.data_dir)
            self.engine.refresh_keepalive_cache()
            return self._tool_result("keepalive", res)

        if action == "keepalive_restore":
            if not bool(data.get("confirm", False)):
                return self._tool_result(
                    "keepalive_restore requires explicit confirm=True.",
                    {"ok": False, "error": "Khôi phục Registry HKLM yêu cầu confirm=True."},
                    is_error=True,
                )
            elevate = bool(data.get("elevate_uac", True))
            res = restore_keepalive_default(elevate_uac=elevate, data_dir=self.engine.data_dir)
            self.engine.refresh_keepalive_cache()
            return self._tool_result("keepalive", res)

        if action == "rescan_customizations":
            custom = self.engine.refresh_customizations()
            return self._tool_result("ok", {"ok": True, "customizations": custom})

        if action == "install_hooks":
            if not isinstance(data.get("enabled", True), bool) or not isinstance(data.get("remove", False), bool):
                return self._tool_result(
                    "Invalid boolean parameter for install_hooks.",
                    {"ok": False, "error": "Tham số install_hooks không hợp lệ."},
                    is_error=True,
                )
            res = install_or_toggle_hud_hooks(
                enabled=bool(data.get("enabled", True)),
                include_tool_guard=bool(data.get("include_tool_guard", True)),
                remove=bool(data.get("remove", False)),
            )
            custom = self.engine.refresh_customizations()
            self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {**res, "customizations": custom})

        if action == "generate_model_rule":
            raw_ws = str(data.get("workspace_path") or "").strip()
            ws_path = Path(raw_ws) if raw_ws else self.engine._resolve_active_workspace_path(self.engine._active_ledger())
            if ws_path is None or not ws_path.is_dir():
                return self._tool_result("invalid_workspace", {"ok": False, "error": "Không xác định được thư mục workspace hợp lệ."})
            if not self._is_within_workspaces(ws_path):
                return self._tool_result(
                    "workspace_out_of_bounds",
                    {"ok": False, "error": "Từ chối ghi rule ngoài thư mục workspace đang hoạt động."},
                    is_error=True,
                )
            pname = str(data.get("project_name") or ws_path.name)
            if bool(data.get("preview_only", False)):
                return self._tool_result(
                    "preview",
                    {
                        "ok": True,
                        "path": str(ws_path / ".agents" / "rules" / "model-strategy.md"),
                        "content": render_model_strategy_rule(ws_path, project_name=pname),
                    },
                )
            res = write_workspace_model_strategy_rule(ws_path, project_name=pname)
            custom = self.engine.refresh_customizations()
            self.engine.tick_once(force_all=False)
            return self._tool_result("ok", {**res, "customizations": custom})

        if action == "sessions_summary":
            state = self._ensure_state()
            return self._tool_result(
                "ok",
                {
                    "ok": True,
                    "sessions": state.get("sessions", []),
                    "miss_reasons_summary": self.engine.build_miss_reasons_summary(),
                },
            )

        if action == "export_json":
            sid = str(data.get("session_id") or "").strip()
            ledger = self.engine.transcript.sessions.get(sid) if sid else self.engine._active_ledger()
            if ledger is None:
                return self._tool_result("not_found", {"ok": False, "error": "Không tìm thấy phiên."})
            alias = self.engine.settings.session_aliases.get(ledger.session_id, "")
            tag = self.engine.settings.session_tags.get(ledger.session_id, "")
            payload = {
                "exported_at": time.time(),
                "session": ledger.summary_dict(alias=alias, tag=tag),
                "steps": [st.to_dict() for st in ledger.steps],
            }
            return self._tool_result(
                "export",
                {
                    "ok": True,
                    "filename": f"kv_cache_hud_{ledger.session_id[:12]}.json",
                    "json_text": json.dumps(payload, ensure_ascii=False, indent=2),
                },
            )

        return self._tool_result(f"Unknown control action: {action}", {"ok": False}, is_error=True)

    def handle_jsonrpc(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
            }
        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # True JSON-RPC 2.0 notifications omit the "id" member completely.
        if not has_id:
            return None

        if not isinstance(method, str) or not method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        try:
            if method == "initialize":
                req_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
                result: Dict[str, Any] = {
                    "protocolVersion": req_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "kv-cache-hud", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.list_tools()}
            elif method == "tools/call":
                tname = str(params.get("name") or "")
                targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                if tname == "open_hud":
                    self.last_ui_activity_ts = time.monotonic()
                result = self.call_tool(tname, targs)
            elif method == "resources/list":
                result = {"resources": self.list_resources()}
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                result = self.read_resource(uri)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }


async def run_stdio_server(
    data_dir: Optional[Path] = None,
    app_html_path: Optional[Path] = None,
    enable_os_toast: bool = True,
) -> None:
    resolved_dir = resolve_data_dir(data_dir)
    engine = HudEngine(
        data_dir=resolved_dir,
        plugin_mode=True,
        enable_os_toast=enable_os_toast,
    )
    server = KvCacheMcpAppServer(engine=engine, app_html_path=app_html_path)

    def _adaptive_interval(has_urgent: bool) -> float:
        ui_active = (time.monotonic() - server.last_ui_activity_ts) <= 15.0
        if has_urgent:
            return 0.25 if ui_active else 0.75
        return 0.8 if ui_active else 3.0

    bg_task = asyncio.create_task(engine.loop(get_interval_s=_adaptive_interval))

    loop = asyncio.get_running_loop()
    in_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()

    def _stdin_reader() -> None:
        buf = sys.stdin.buffer
        while True:
            try:
                line = buf.readline()
            except OSError:
                line = b""
            if not line:
                loop.call_soon_threadsafe(in_queue.put_nowait, None)
                break
            loop.call_soon_threadsafe(in_queue.put_nowait, line)

    reader_thread = threading.Thread(target=_stdin_reader, daemon=True)
    reader_thread.start()

    # Guard stdout against accidental print() writes that would corrupt the JSON-RPC stdio stream.
    orig_stdout = sys.stdout
    out_buf = orig_stdout.buffer
    sys.stdout = sys.stderr
    write_lock = asyncio.Lock()
    in_flight: set[asyncio.Task[None]] = set()

    async def _write_json(obj: Dict[str, Any]) -> None:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        async with write_lock:
            out_buf.write(raw)
            out_buf.flush()

    async def _dispatch(msg: Any) -> None:
        reply = await asyncio.to_thread(server.handle_jsonrpc, msg)
        if reply is not None:
            await _write_json(reply)

    try:
        while True:
            raw_line = await in_queue.get()
            if raw_line is None:
                break
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                await _write_json(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
                continue

            task = asyncio.create_task(_dispatch(msg))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
        if in_flight:
            await asyncio.gather(*list(in_flight), return_exceptions=True)
    finally:
        sys.stdout = orig_stdout
        engine.stop()
        bg_task.cancel()
        try:
            await bg_task
        except asyncio.CancelledError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="KV Cache HUD Native MCP App Server (Stdio)")
    parser.add_argument("--data-dir", type=str, default="", help="Persistent plugin data directory (${PLUGIN_DATA})")
    parser.add_argument("--app-html", type=str, default="", help="Path to single-file MCP App HTML")
    parser.add_argument("--no-toast", action="store_true", help="Disable Windows Toast & OS audio chimes")
    args = parser.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else None
    app_html = Path(args.app_html) if args.app_html else None
    asyncio.run(run_stdio_server(data_dir=data_dir, app_html_path=app_html, enable_os_toast=not args.no_toast))


if __name__ == "__main__":
    main()
