from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set

try:
    from aiohttp import WSMsgType, web
except ImportError:  # Allow zero-dependency MCP plugin mode without aiohttp
    WSMsgType = None  # type: ignore[assignment]
    web = None  # type: ignore[assignment]

from .analytics import build_cost_analytics, compute_context_hygiene
from .config import (
    DEFAULT_PORT,
    PORT_SCAN_RANGE,
    HudSettings,
    default_antigravity_dir,
    project_root_dir,
)
from .customization_scanner import (
    install_or_toggle_hud_hooks,
    render_model_strategy_rule,
    scan_customizations,
    write_workspace_model_strategy_rule,
)
from .handoff_builder import build_handoff_prompt
from .hook_ipc import HookEventTailer, resolve_data_dir, write_hud_snapshot
from .net_probe_win import NetProbeWin
from .net_probe_wsl import NetProbeWsl
from .network_tuner import (
    apply_keepalive_15s,
    read_windows_keepalive,
    read_wsl_keepalive,
    restore_keepalive_default,
)
from .preflight_filter import PreflightFilter
from .process_watcher import ProcessWatcher
from .prompt_compiler import compile_prompt
from .quota_guardian import QuotaGuardian, SavingsTracker
from .step_fsm import (
    PHASE_IDLE,
    PHASE_THINKING,
    PHASE_TOOL,
    PHASE_UPLOAD_TTFB,
    StepLifecycleFSM,
    build_latency_profile,
)
from .tier_advisor import evaluate_tier_advice
from .transcript_watcher import SessionLedger, TranscriptWatcher
from .tray_icon import HudTrayIcon

_SWARM_TOOL_NAMES = {
    "swarm",
    "swarm_wait",
    "read_board",
    "post_message",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "send_message",
}


def _ledger_has_swarm_tools(ledger: Optional[SessionLedger]) -> bool:
    if ledger is None:
        return False
    for t in ledger.pending_tools:
        if str(t or "").strip().lower() in _SWARM_TOOL_NAMES:
            return True
    for act in ledger.recent_actions:
        if isinstance(act, dict) and str(act.get("tool") or "").strip().lower() in _SWARM_TOOL_NAMES:
            return True
    for st in ledger.steps:
        for t in st.tool_calls:
            if str(t or "").strip().lower() in _SWARM_TOOL_NAMES:
                return True
    return False


class HudEngine:
    def __init__(
        self,
        antigravity_dir: Optional[Path] = None,
        settings_path: Optional[Path] = None,
        enable_os_toast: bool = True,
        data_dir: Optional[Path] = None,
        plugin_mode: bool = False,
    ) -> None:
        self.agy_dir = antigravity_dir or default_antigravity_dir()
        self.plugin_mode = plugin_mode
        if data_dir is not None or plugin_mode:
            self.data_dir = resolve_data_dir(data_dir)
        elif settings_path is not None:
            self.data_dir = settings_path.parent
        else:
            self.data_dir = resolve_data_dir()
        self._tick_lock = threading.RLock()
        self.settings_path = settings_path or (self.data_dir / "hud_settings.json")
        self.settings = HudSettings.load(self.settings_path)

        self.transcript = TranscriptWatcher(
            self.agy_dir,
            ttl_seconds=self.settings.ttl_seconds,
            bloat_threshold=self.settings.bloat_threshold_tokens,
            miss_ratio_threshold=self.settings.cache_miss_ratio_threshold,
            miss_min_prev_context=self.settings.cache_miss_min_prev_context,
            hidden_session_ids=self.settings.hidden_session_ids,
        )
        self.proc_watcher = ProcessWatcher()
        self.net_win = NetProbeWin()
        self.net_wsl = NetProbeWsl(self.settings.wsl_distro)
        self.fsm = StepLifecycleFSM(
            ttl_seconds=self.settings.ttl_seconds,
            slow_tpu_seconds=self.settings.slow_tpu_seconds,
        )
        self.guardian = QuotaGuardian(enable_os_toast=enable_os_toast)
        self.savings = SavingsTracker(started_ts=time.time())
        self.preflight = PreflightFilter(
            config_path=self.data_dir / "filter_rules.json",
            log_path=self.data_dir / "filter_events.jsonl",
        )
        self.hook_tailer = HookEventTailer(self.data_dir)
        self.bound_port = DEFAULT_PORT
        self._initial_scan_done = False

        self.ws_clients: Set[Any] = set()
        self.net_history: Deque[Dict[str, Any]] = deque(maxlen=80)
        self._last_transcript_poll = 0.0
        self._last_wsl_poll = 0.0
        self._last_keepalive_poll = 0.0
        self._last_custom_scan = 0.0
        self._last_analytics_ts = 0.0
        self._last_snapshot_write = 0.0
        self._last_broadcast = 0.0
        self._cached_wsl: Dict[str, Any] = {"distros": [], "sockets": [], "distro_running": False}
        self._cached_customizations: Dict[str, Any] = {}
        self._cached_analytics: Dict[str, Any] = {}
        self._cached_keepalive: Dict[str, Any] = {
            "windows": read_windows_keepalive(),
            "wsl": {"running": False, "keepalive_s": None, "label": "Chưa kiểm tra"},
        }
        self._latest_state: Dict[str, Any] = {}
        self._running = False

    def _resolve_top_level_parent(self, cand: SessionLedger) -> SessionLedger:
        visited: Set[str] = {cand.session_id}
        while cand.parent_session_id:
            parent = self.transcript.sessions.get(cand.parent_session_id)
            if parent is None or parent.session_id in visited:
                break
            visited.add(parent.session_id)
            cand = parent
        return cand

    def _active_ledger(self) -> Optional[SessionLedger]:
        if self.settings.view_scope == "workspace" and self.settings.selected_workspace:
            target_ws = self.settings.selected_workspace
            ws_matches = [s for s in self.transcript.sessions.values() if s.project_name == target_ws]
            if ws_matches:
                pinned = self.transcript.sessions.get(self.settings.pinned_session_id)
                if not self.settings.auto_follow and pinned is not None and pinned.project_name == target_ws:
                    return pinned
                ws_matches.sort(
                    key=lambda s: (not (bool(s.parent_session_id) or int(s.nesting_depth) > 0), bool(s.is_running), float(s.file_mtime)),
                    reverse=True,
                )
                return ws_matches[0]

        if (
            self.settings.auto_follow
            and self.hook_tailer.last_active_conv_id
            and (time.time() - self.hook_tailer.last_active_conv_ts) <= 15.0
            and self.hook_tailer.last_active_conv_id in self.transcript.sessions
        ):
            return self._resolve_top_level_parent(self.transcript.sessions[self.hook_tailer.last_active_conv_id])
        sid = self.transcript.pick_active_session_id(
            self.settings.auto_follow,
            self.settings.pinned_session_id,
        )
        picked = self.transcript.sessions.get(sid) if sid else None
        if picked is not None and self.settings.auto_follow:
            return self._resolve_top_level_parent(picked)
        return picked

    def refresh_keepalive_cache(self) -> Dict[str, Any]:
        win_ka = read_windows_keepalive()
        wsl_ka = read_wsl_keepalive(
            self.settings.wsl_distro,
            bool(self._cached_wsl.get("distro_running", False)),
        )
        self._cached_keepalive = {"windows": win_ka, "wsl": wsl_ka}
        return self._cached_keepalive

    def _resolve_active_workspace_path(self, ledger: Optional[SessionLedger]) -> Optional[Path]:
        if ledger and ledger.workspace_path:
            p = Path(ledger.workspace_path)
            if p.is_dir():
                return p
        for s in sorted(self.transcript.sessions.values(), key=lambda x: x.file_mtime, reverse=True):
            if s.workspace_path:
                p = Path(s.workspace_path)
                if p.is_dir():
                    return p
        return project_root_dir().parent

    def refresh_customizations(self, ledger: Optional[SessionLedger] = None) -> Dict[str, Any]:
        ws_path = self._resolve_active_workspace_path(ledger or self._active_ledger())
        self._cached_customizations = scan_customizations(workspace_path=ws_path, antigravity_dir=self.agy_dir)
        self._last_custom_scan = time.time()
        return self._cached_customizations

    def _enrich_session_summary(
        self,
        ledger: SessionLedger,
        fsm_by_sid: Dict[str, Dict[str, object]],
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts_now = now if now is not None else time.time()
        alias = self.settings.session_aliases.get(ledger.session_id, "")
        tag = self.settings.session_tags.get(ledger.session_id, "")
        base = ledger.summary_dict(alias=alias, tag=tag)
        f_out = fsm_by_sid.get(ledger.session_id, {})
        desc_ids = self.transcript.get_descendant_ids(ledger.session_id)
        rollup_cache = ledger.total_cache_read
        rollup_fresh = ledger.total_fresh_input
        rollup_out = ledger.total_output
        rollup_steps = len(ledger.steps)
        for cid in desc_ids:
            child = self.transcript.sessions.get(cid)
            if child:
                rollup_cache += child.total_cache_read
                rollup_fresh += child.total_fresh_input
                rollup_out += child.total_output
                rollup_steps += len(child.steps)

        direct_children = [
            c for c in self.transcript.sessions.values()
            if c.parent_session_id == ledger.session_id
        ]
        total_children_count = len(direct_children)
        active_children_count = 0
        for child in direct_children:
            c_phase = str(fsm_by_sid.get(child.session_id, {}).get("phase", ""))
            if (
                child.is_running
                or child.not_fully_idle
                or child.pending_hint in ("WAITING_TPU", "TOOL_LOCAL")
                or c_phase in (PHASE_UPLOAD_TTFB, PHASE_THINKING, PHASE_TOOL)
            ):
                active_children_count += 1

        has_swarm_tools = _ledger_has_swarm_tools(ledger)
        is_swarm_coordinator = bool(has_swarm_tools or total_children_count > 0)
        is_worker = bool(int(ledger.nesting_depth) > 0 or bool(ledger.parent_session_id))

        base.update(
            {
                "phase": str(f_out.get("phase", PHASE_IDLE)),
                "phase_elapsed_s": float(f_out.get("phase_elapsed_s", 0.0)),
                "ttl_remaining_s": float(f_out.get("ttl_remaining_s", 0.0)),
                "ttl_temp": str(f_out.get("ttl_temp", "EVAPORATED")),
                "is_slow_tpu": bool(f_out.get("is_slow_tpu", False)),
                "active_tools": list(f_out.get("active_tools", [])),
                "subagent_ids": desc_ids,
                "subagent_count": len(desc_ids),
                "rollup_cache_read": rollup_cache,
                "rollup_fresh_input": rollup_fresh,
                "rollup_output": rollup_out,
                "rollup_steps": rollup_steps,
                "has_swarm_tools": has_swarm_tools,
                "is_swarm_coordinator": is_swarm_coordinator,
                "is_worker": is_worker,
                "active_children_count": active_children_count,
                "total_children_count": total_children_count,
                "swarm_total_fresh": rollup_fresh,
            }
        )
        return base

    def _resolve_scope_ledgers(
        self,
        now: float,
        active_ledger: Optional[SessionLedger],
        fsm_by_sid: Dict[str, Dict[str, object]],
    ) -> tuple[str, List[SessionLedger]]:
        scope = self.settings.view_scope
        all_ledgers = sorted(
            self.transcript.sessions.values(),
            key=lambda x: x.file_mtime,
            reverse=True,
        )
        if not all_ledgers:
            return "Đa phiên", []

        if scope == "workspace":
            target_ws = self.settings.selected_workspace
            if not target_ws or not any(s.project_name == target_ws for s in all_ledgers):
                target_ws = active_ledger.project_name if active_ledger else all_ledgers[0].project_name
            matched = [s for s in all_ledgers if s.project_name == target_ws]
            return f"Dự án: {target_ws}", matched

        if scope == "session":
            if active_ledger is None:
                return "Đơn phiên", []
            picked = [active_ledger]
            if self.settings.include_subagents:
                for cid in self.transcript.get_descendant_ids(active_ledger.session_id):
                    child = self.transcript.sessions.get(cid)
                    if child:
                        picked.append(child)
            alias = self.settings.session_aliases.get(active_ledger.session_id, "")
            label = alias or active_ledger.title or active_ledger.session_id[:12]
            return label, picked

        # Default: parallel multi-session scope
        win = self.settings.parallel_window
        if win == "all":
            return "Tất cả phiên", all_ledgers

        cutoff = 86400.0 if win == "today" else 7200.0
        selected_ids: Set[str] = set()
        for s in all_ledgers:
            ttl = float(fsm_by_sid.get(s.session_id, {}).get("ttl_remaining_s", 0.0))
            if s.is_running or ttl > 0.0 or (now - s.file_mtime) <= cutoff:
                selected_ids.add(s.session_id)
                for cid in self.transcript.get_descendant_ids(s.session_id):
                    if cid in self.transcript.sessions:
                        selected_ids.add(cid)

        if not selected_ids:
            top = all_ledgers[0]
            selected_ids.add(top.session_id)
            for cid in self.transcript.get_descendant_ids(top.session_id):
                if cid in self.transcript.sessions:
                    selected_ids.add(cid)

        matched = [s for s in all_ledgers if s.session_id in selected_ids]
        label = "Đa phiên (Hôm nay)" if win == "today" else "Đa phiên (Đang mở)"
        return label, matched

    def _build_scope_summary(
        self,
        scope_label: str,
        ledgers: List[SessionLedger],
        fsm_by_sid: Dict[str, Dict[str, object]],
    ) -> Dict[str, Any]:
        total_cache = sum(s.total_cache_read for s in ledgers)
        total_fresh = sum(s.total_fresh_input for s in ledgers)
        total_out = sum(s.total_output for s in ledgers)
        total_prompt = total_cache + total_fresh
        cache_pct = (total_cache / total_prompt * 100.0) if total_prompt > 0 else 0.0
        fresh_pct = (total_fresh / total_prompt * 100.0) if total_prompt > 0 else 0.0
        miss_count = sum(s.cache_miss_count for s in ledgers)
        bloat_count = sum(s.bloat_count for s in ledgers)
        llm_steps = sum(len(s.steps) for s in ledgers)
        running_count = sum(1 for s in ledgers if s.is_running)
        subagent_count = sum(1 for s in ledgers if s.parent_session_id)

        warm_items: List[tuple[float, SessionLedger, int]] = []
        total_warm_ctx = 0
        models: List[str] = []
        for s in ledgers:
            if s.current_model and s.current_model != "Unknown" and s.current_model not in models:
                models.append(s.current_model)
            ttl = float(fsm_by_sid.get(s.session_id, {}).get("ttl_remaining_s", 0.0))
            ctx = s.steps[-1].context_tokens if s.steps else 0
            if ttl > 0.0 and ctx > 0:
                warm_items.append((ttl, s, ctx))
                total_warm_ctx += ctx

        warm_items.sort(key=lambda x: x[0])
        min_ttl = warm_items[0][0] if warm_items else 0.0
        min_ttl_ledger = warm_items[0][1] if warm_items else (ledgers[0] if ledgers else None)
        min_ttl_title = ""
        min_ttl_sid = ""
        min_ttl_proj = ""
        if min_ttl_ledger is not None:
            min_ttl_sid = min_ttl_ledger.session_id
            min_ttl_title = (
                self.settings.session_aliases.get(min_ttl_sid, "")
                or min_ttl_ledger.title
                or min_ttl_sid[:12]
            )
            min_ttl_proj = min_ttl_ledger.project_name

        return {
            "scope": self.settings.view_scope,
            "scope_label": scope_label,
            "session_count": len(ledgers),
            "running_count": running_count,
            "warm_count": len(warm_items),
            "subagent_count": subagent_count,
            "total_cache_read": total_cache,
            "total_fresh_input": total_fresh,
            "total_output": total_out,
            "total_prompt": total_prompt,
            "cache_pct": round(cache_pct, 1),
            "fresh_pct": round(fresh_pct, 1),
            "cache_miss_count": miss_count,
            "bloat_count": bloat_count,
            "llm_steps": llm_steps,
            "total_context_warm": total_warm_ctx,
            "min_ttl_remaining_s": round(min_ttl, 1),
            "min_ttl_session_id": min_ttl_sid,
            "min_ttl_session_title": min_ttl_title,
            "min_ttl_project_name": min_ttl_proj,
            "models": models[:4],
        }

    @staticmethod
    def _build_projects_summary(enriched_sessions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        by_proj: Dict[str, Dict[str, Any]] = {}
        for s in enriched_sessions:
            pname = str(s.get("project_name") or "Chưa gắn dự án")
            bucket = by_proj.get(pname)
            if bucket is None:
                bucket = {
                    "project_name": pname,
                    "workspace_path": str(s.get("workspace_path") or ""),
                    "session_count": 0,
                    "running_count": 0,
                    "warm_count": 0,
                    "total_cache_read": 0,
                    "total_fresh_input": 0,
                    "total_output": 0,
                    "cache_miss_count": 0,
                    "llm_steps": 0,
                    "latest_mtime": 0.0,
                    "latest_prompt": "",
                    "latest_action": None,
                    "recent_files": [],
                    "checklist_done": 0,
                    "checklist_total": 0,
                    "checklist_source": "",
                    "session_ids": [],
                }
                by_proj[pname] = bucket

            if not bucket["workspace_path"] and s.get("workspace_path"):
                bucket["workspace_path"] = str(s["workspace_path"])
            bucket["session_count"] += 1
            if s.get("is_running"):
                bucket["running_count"] += 1
            if float(s.get("ttl_remaining_s", 0.0)) > 0.0:
                bucket["warm_count"] += 1
            bucket["total_cache_read"] += int(s.get("total_cache_read", 0))
            bucket["total_fresh_input"] += int(s.get("total_fresh_input", 0))
            bucket["total_output"] += int(s.get("total_output", 0))
            bucket["cache_miss_count"] += int(s.get("cache_miss_count", 0))
            bucket["llm_steps"] += int(s.get("llm_steps", 0))
            bucket["session_ids"].append(s["session_id"])

            if float(s.get("file_mtime", 0.0)) >= bucket["latest_mtime"]:
                bucket["latest_mtime"] = float(s.get("file_mtime", 0.0))
                if s.get("last_user_prompt"):
                    bucket["latest_prompt"] = str(s["last_user_prompt"])
                elif s.get("first_user_prompt") and not bucket["latest_prompt"]:
                    bucket["latest_prompt"] = str(s["first_user_prompt"])
                acts = s.get("recent_actions") or []
                if acts:
                    bucket["latest_action"] = acts[-1]
                if int(s.get("checklist_total", 0)) > 0:
                    bucket["checklist_done"] = int(s["checklist_done"])
                    bucket["checklist_total"] = int(s["checklist_total"])
                    bucket["checklist_source"] = str(s.get("checklist_source") or "")

            for fp in s.get("recent_files") or []:
                if fp not in bucket["recent_files"] and len(bucket["recent_files"]) < 6:
                    bucket["recent_files"].append(fp)

        projects: List[Dict[str, Any]] = []
        for p in by_proj.values():
            tp = p["total_cache_read"] + p["total_fresh_input"]
            p["total_prompt"] = tp
            p["cache_pct"] = round((p["total_cache_read"] / tp * 100.0) if tp > 0 else 0.0, 1)
            p["fresh_pct"] = round((p["total_fresh_input"] / tp * 100.0) if tp > 0 else 0.0, 1)
            projects.append(p)

        projects.sort(
            key=lambda x: (x["running_count"], x["warm_count"], x["latest_mtime"]),
            reverse=True,
        )
        return projects

    def select_preset_session_ids(self, preset: str, now: float) -> List[str]:
        picked: List[str] = []
        for sid, ledger in self.transcript.sessions.items():
            if ledger.is_running:
                continue
            age = max(0.0, now - ledger.file_mtime)
            if preset == "older_24h" and age > 86400.0:
                picked.append(sid)
            elif preset == "older_7d" and age > 7 * 86400.0:
                picked.append(sid)
            elif preset == "tiny_lt3" and len(ledger.steps) < 3:
                picked.append(sid)
            elif preset == "all_idle":
                if not self.settings.auto_follow and sid == self.settings.pinned_session_id:
                    continue
                picked.append(sid)
        return picked

    def tick_once(self, force_all: bool = False) -> tuple[Dict[str, Any], bool]:
        with self._tick_lock:
            return self._tick_once_unlocked(force_all=force_all)

    def _tick_once_unlocked(self, force_all: bool = False) -> tuple[Dict[str, Any], bool]:
        now = time.time()
        proc_info = self.proc_watcher.inspect_targets()
        net_snap = self.net_win.poll(now, proc_info)

        updated_steps: Dict[str, list] = {}
        if force_all or (now - self._last_transcript_poll) >= 0.2:
            self._last_transcript_poll = now
            was_bootstrapped = self._initial_scan_done
            updated_steps = self.transcript.poll(now, force_db=force_all)
            self._initial_scan_done = True
            if was_bootstrapped and updated_steps:
                if self.savings.record_live_updates(
                    self.transcript.sessions, updated_steps, self.guardian, self.settings
                ):
                    self.settings.save(self.settings_path)

        if force_all or (now - self._last_wsl_poll) >= 2.0:
            self._last_wsl_poll = now
            self.net_wsl.distro = self.settings.wsl_distro
            self._cached_wsl = self.net_wsl.poll(now, active=(self.settings.environment == "wsl2"))

        if force_all or (now - self._last_keepalive_poll) >= 5.0:
            self._last_keepalive_poll = now
            self.refresh_keepalive_cache()

        self.hook_tailer.poll(now)
        for sid, ws_path in self.hook_tailer.workspace_by_sid.items():
            s_led = self.transcript.sessions.get(sid)
            if s_led is not None and (not s_led.workspace_path or s_led.project_name == "Chưa gắn dự án"):
                s_led.workspace_path = ws_path
                parts = [p for p in ws_path.replace("\\", "/").split("/") if p]
                if parts:
                    s_led.project_name = parts[-1]
        ledger = self._active_ledger()
        active_sid = ledger.session_id if ledger else ""
        if force_all or not self._cached_customizations or (now - self._last_custom_scan) >= 10.0:
            self.refresh_customizations(ledger)
        hook_signals_by_sid = {
            sid: self.hook_tailer.signals_for_session(sid)
            for sid in self.transcript.sessions.keys()
        }
        fsm_by_sid = self.fsm.update_all(
            now,
            self.transcript.sessions,
            updated_steps,
            net_snap,
            proc_info,
            active_sid,
            hook_signals_by_sid=hook_signals_by_sid,
        )
        fsm_out = fsm_by_sid.get(active_sid) if active_sid else self.fsm._empty_output(net_snap)
        tier_advice = evaluate_tier_advice(
            ledger,
            fsm_out,
            self.transcript.sessions,
            always_on_tokens=int(self._cached_customizations.get("always_on_tokens", 0)),
        )
        guard_out = self.guardian.evaluate_all(
            now,
            self.transcript.sessions,
            fsm_by_sid,
            active_sid,
            net_snap,
            self.settings,
            aliases=self.settings.session_aliases,
        )

        self.net_history.append(
            {
                "ts": round(now, 1),
                "out_kbps": net_snap["out_kbps"],
                "in_kbps": net_snap["in_kbps"],
                "rtt_ms": net_snap["smoothed_rtt_ms"],
                "retrans": net_snap["retrans_delta"],
            }
        )

        ordered_ledgers = sorted(
            self.transcript.sessions.values(),
            key=lambda x: x.file_mtime,
            reverse=True,
        )
        sessions_list = [self._enrich_session_summary(s, fsm_by_sid, now=now) for s in ordered_ledgers]

        if self.settings.view_scope == "workspace":
            target_ws = self.settings.selected_workspace or (ledger.project_name if ledger else "")
            ws_sessions = [s for s in sessions_list if s.get("project_name") == target_ws] if target_ws else sessions_list
            live_sessions = list(ws_sessions)
        else:
            live_sessions = [
                s
                for s in sessions_list
                if s["is_running"] or s["ttl_remaining_s"] > 0.0 or (now - float(s["file_mtime"])) <= 7200.0
            ]
        if not live_sessions and sessions_list:
            live_sessions = [sessions_list[0]]
        live_sessions.sort(
            key=lambda s: (
                not bool(s.get("is_worker", False)),
                bool(s["is_running"]),
                float(s["ttl_remaining_s"]) > 0.0,
                float(s["file_mtime"]),
            ),
            reverse=True,
        )

        projects_list = self._build_projects_summary(sessions_list)
        scope_label, scope_ledgers = self._resolve_scope_ledgers(now, ledger, fsm_by_sid)
        scope_summary = self._build_scope_summary(scope_label, scope_ledgers, fsm_by_sid)

        merged_records = []
        merged_steps_dicts: List[Dict[str, Any]] = []
        for s_led in scope_ledgers:
            s_alias = self.settings.session_aliases.get(s_led.session_id, "")
            s_title = s_alias or s_led.title or s_led.agent_name or s_led.session_id[:12]
            for st in s_led.steps:
                merged_records.append(st)
                d = st.to_dict()
                d["session_id"] = s_led.session_id
                d["session_title"] = s_title
                d["project_name"] = s_led.project_name
                d["agent_name"] = s_led.agent_name
                merged_steps_dicts.append(d)

        merged_steps_dicts.sort(key=lambda x: (x["timestamp"], x["step_index"]))
        steps_payload = merged_steps_dicts[-500:]
        merged_records.sort(key=lambda r: (r.timestamp, r.step_index))
        latency_profile = build_latency_profile(merged_records)

        active_summary = (
            next((s for s in sessions_list if s["session_id"] == active_sid), None)
            if active_sid
            else None
        )

        any_running_phase = any(
            str(f.get("phase", PHASE_IDLE)) != PHASE_IDLE for f in fsm_by_sid.values()
        )

        if force_all or not self._cached_analytics or (now - self._last_analytics_ts) >= 5.0:
            self._last_analytics_ts = now
            self._cached_analytics = build_cost_analytics(self.transcript.sessions.values(), now=now, days=7)

        active_doom = sum(1 for e in self.hook_tailer.doom_loop_breaks if e.get("conversation_id") == active_sid)
        active_dup = sum(1 for e in self.hook_tailer.dup_read_blocks if e.get("conversation_id") == active_sid)
        context_hygiene = compute_context_hygiene(
            ledger,
            doom_loop_breaks=active_doom,
            dup_read_blocks=active_dup,
        )

        state = {
            "server_ts": now,
            "plugin_mode": self.plugin_mode,
            "settings": {
                "auto_follow": self.settings.auto_follow,
                "pinned_session_id": self.settings.pinned_session_id,
                "environment": self.settings.environment,
                "wsl_distro": self.settings.wsl_distro,
                "sound_enabled": self.settings.sound_enabled,
                "toast_enabled": self.settings.toast_enabled,
                "guard_mode": self.settings.guard_mode,
                "auto_guard_tokens": self.settings.auto_guard_tokens,
                "bloat_threshold_tokens": self.settings.bloat_threshold_tokens,
                "slow_tpu_seconds": self.settings.slow_tpu_seconds,
                "view_scope": self.settings.view_scope,
                "parallel_window": self.settings.parallel_window,
                "selected_workspace": self.settings.selected_workspace,
                "include_subagents": self.settings.include_subagents,
            },
            "active_session": active_summary,
            "scope_summary": scope_summary,
            "live_sessions": live_sessions[:12],
            "projects": projects_list,
            "sessions": sessions_list,
            "hidden_count": len(self.transcript.hidden_sessions),
            "steps": steps_payload,
            "latency_profile": latency_profile,
            "fsm": fsm_out,
            "guardian": guard_out,
            "savings": self.savings.to_dict(self.settings),
            "network": {
                **net_snap,
                "wsl": self._cached_wsl,
                "keepalive": self._cached_keepalive,
            },
            "process": proc_info,
            "net_history": list(self.net_history),
            "tier_advisor": tier_advice,
            "context_hygiene": context_hygiene,
            "customizations": self._cached_customizations,
            "analytics": self._cached_analytics,
            "preflight": {
                "config": asdict(self.preflight.config),
                "recent_events": self.preflight.recent_events(limit=25),
                "bloat_shield_count": len(self.hook_tailer.bloat_shield_events),
                "bloat_shield_recent": list(self.hook_tailer.bloat_shield_events[-10:]),
                "cold_cache_blocks_count": len(self.hook_tailer.cold_cache_blocks),
                "pre_swarm_hygiene_blocks_count": len(self.hook_tailer.pre_swarm_blocks),
                "doom_loop_breaks_count": len(self.hook_tailer.doom_loop_breaks),
                "dup_read_blocks_count": len(self.hook_tailer.dup_read_blocks),
                "dup_read_saved_tokens": self.hook_tailer.dup_read_saved_tokens,
                "spend_cap_hits_count": len(self.hook_tailer.spend_cap_hits),
                "cmd_diet_count": len(self.hook_tailer.cmd_diet_events),
                "cmd_diet_saved_tokens": self.hook_tailer.cmd_diet_saved_tokens,
                "unverified_edit_stops_count": len(self.hook_tailer.unverified_edit_stops),
            },
        }
        self._latest_state = state
        if force_all or (now - self._last_snapshot_write) >= 1.0:
            self._last_snapshot_write = now
            snap_sessions: Dict[str, Any] = {}
            for s in sessions_list[:30]:
                sid_key = s["session_id"]
                s_led = self.transcript.sessions.get(sid_key)
                last_st = s_led.steps[-1] if (s_led and s_led.steps) else None
                snap_sessions[sid_key] = {
                    "title": s["title"],
                    "model": s["current_model"],
                    "current_context": s["current_context"],
                    "total_fresh_input": s_led.total_fresh_input if s_led else int(s.get("total_fresh_input", 0)),
                    "ttl_remaining_s": s["ttl_remaining_s"],
                    "last_touch_ts": s_led.last_touch_ts if s_led else 0.0,
                    "cache_pct": s["cache_pct"],
                    "last_step_index": last_st.step_index if last_st else 0,
                    "last_step_fresh": last_st.input_tokens if last_st else 0,
                    "last_step_delta": last_st.delta_context if last_st else 0,
                    "last_step_miss": bool(last_st.is_cache_miss) if last_st else False,
                    "last_step_bloat": bool(last_st.is_bloat) if last_st else False,
                    "last_miss_reason": last_st.miss_reason if last_st else "",
                    "parent_session_id": s_led.parent_session_id if s_led else "",
                    "nesting_depth": int(s_led.nesting_depth) if s_led else 0,
                    "agent_name": s_led.agent_name if s_led else "",
                    "is_running": bool(s_led.is_running) if s_led else False,
                    "not_fully_idle": bool(s_led.not_fully_idle) if s_led else False,
                    "pending_hint": s_led.pending_hint if s_led else "IDLE",
                    "has_swarm_tools": bool(s.get("has_swarm_tools", False)),
                    "active_children_count": int(s.get("active_children_count", 0)),
                    "total_children_count": int(s.get("total_children_count", 0)),
                }
            write_hud_snapshot(
                self.data_dir,
                {
                    "ts": now,
                    "ttl_seconds": self.settings.ttl_seconds,
                    "active_session_id": active_sid,
                    "tier_inline_hint": str(tier_advice.get("inline_hint") or ""),
                    "sessions": snap_sessions,
                },
            )
        has_urgent = bool(updated_steps or any_running_phase or guard_out.get("triggered_alert"))
        return state, has_urgent

    def build_miss_reasons_summary(self) -> Dict[str, int]:
        miss_reasons: Dict[str, int] = {}
        for ledger in self.transcript.sessions.values():
            for st in ledger.steps:
                if st.is_cache_miss:
                    r = st.miss_reason or "UNKNOWN"
                    miss_reasons[r] = miss_reasons.get(r, 0) + 1
        return miss_reasons

    async def loop(self) -> None:
        self._running = True
        await asyncio.to_thread(self.tick_once, True)
        while self._running:
            t0 = time.monotonic()
            state, has_urgent = await asyncio.to_thread(self.tick_once, False)
            now = time.time()
            interval = 0.1 if has_urgent else 0.5
            if self.ws_clients and (now - self._last_broadcast) >= interval:
                self._last_broadcast = now
                payload = json.dumps(state, ensure_ascii=False)
                dead: List[web.WebSocketResponse] = []
                for ws in list(self.ws_clients):
                    try:
                        await ws.send_str(payload)
                    except (ConnectionError, RuntimeError):
                        dead.append(ws)
                for ws in dead:
                    self.ws_clients.discard(ws)

            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.02, 0.1 - elapsed))

    def stop(self) -> None:
        self._running = False


def build_app(
    engine: HudEngine,
    on_shutdown: Optional[Callable[[], None]] = None,
) -> web.Application:
    app = web.Application()
    static_dir = project_root_dir() / "static"

    async def handle_index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(static_dir / "index.html")

    async def handle_favicon(_request: web.Request) -> web.Response:
        ico_path = static_dir / "hud_icon.ico"
        if ico_path.exists():
            return web.FileResponse(ico_path)
        return web.Response(status=204)

    async def handle_state(_request: web.Request) -> web.Response:
        if not engine._latest_state:
            engine.tick_once(force_all=True)
        return web.json_response(engine._latest_state)

    async def handle_sessions(_request: web.Request) -> web.Response:
        if not engine._latest_state:
            engine.tick_once(force_all=True)
        sessions = engine._latest_state.get("sessions", [])
        miss_reasons: Dict[str, int] = {}
        for ledger in engine.transcript.sessions.values():
            for st in ledger.steps:
                if st.is_cache_miss:
                    r = st.miss_reason or "UNKNOWN"
                    miss_reasons[r] = miss_reasons.get(r, 0) + 1
        return web.json_response({"sessions": sessions, "miss_reasons_summary": miss_reasons})

    async def handle_select_session(request: web.Request) -> web.Response:
        data = await request.json()
        if "auto_follow" in data:
            engine.settings.auto_follow = bool(data["auto_follow"])
        if "session_id" in data and data["session_id"]:
            engine.settings.pinned_session_id = str(data["session_id"])
            if "auto_follow" not in data:
                engine.settings.auto_follow = False
        if "environment" in data and data["environment"] in ("windows", "wsl2"):
            engine.settings.environment = str(data["environment"])
        if "wsl_distro" in data and data["wsl_distro"]:
            engine.settings.wsl_distro = str(data["wsl_distro"])
        if "view_scope" in data and data["view_scope"] in ("parallel", "workspace", "session"):
            engine.settings.view_scope = str(data["view_scope"])
        if "parallel_window" in data and data["parallel_window"] in ("active", "today", "all"):
            engine.settings.parallel_window = str(data["parallel_window"])
        if "selected_workspace" in data:
            engine.settings.selected_workspace = str(data["selected_workspace"] or "")
        if "include_subagents" in data:
            engine.settings.include_subagents = bool(data["include_subagents"])
        engine.settings.save(engine.settings_path)
        state, _ = engine.tick_once(force_all=True)
        return web.json_response(
            {
                "ok": True,
                "active_session": state.get("active_session"),
                "scope_summary": state.get("scope_summary"),
                "settings": state.get("settings"),
            }
        )

    async def handle_delete_sessions(request: web.Request) -> web.Response:
        data = await request.json()
        mode = str(data.get("mode") or "hide").strip()
        if mode not in ("hide", "purge_disk"):
            return web.json_response({"ok": False, "error": "Invalid mode"}, status=400)

        preset = str(data.get("preset") or "").strip()
        raw_ids = data.get("session_ids")
        if preset:
            target_ids = engine.select_preset_session_ids(preset, time.time())
        elif isinstance(raw_ids, list):
            target_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        else:
            target_ids = []

        if mode == "purge_disk":
            res = engine.transcript.purge_sessions_disk(target_ids)
        else:
            res = engine.transcript.hide_sessions(target_ids)

        deleted_set = set(res["deleted_ids"])
        if deleted_set:
            if engine.settings.pinned_session_id in deleted_set:
                engine.settings.pinned_session_id = ""
                engine.settings.auto_follow = True
            for sid in deleted_set:
                engine.settings.session_aliases.pop(sid, None)
                engine.settings.session_tags.pop(sid, None)
        engine.settings.hidden_session_ids = sorted(engine.transcript.hidden_sessions)
        engine.settings.save(engine.settings_path)
        engine.tick_once(force_all=True)
        return web.json_response(
            {
                "ok": True,
                "mode": mode,
                "deleted_ids": res["deleted_ids"],
                "skipped_running": res["skipped_running"],
                "errors": res["errors"],
                "hidden_count": len(engine.transcript.hidden_sessions),
            }
        )

    async def handle_restore_hidden_sessions(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            data = {}
        raw_ids = data.get("session_ids") if isinstance(data, dict) else None
        ids = [str(x).strip() for x in raw_ids if str(x).strip()] if isinstance(raw_ids, list) else None
        restored = engine.transcript.restore_hidden_sessions(ids)
        engine.settings.hidden_session_ids = sorted(engine.transcript.hidden_sessions)
        engine.settings.save(engine.settings_path)
        engine.tick_once(force_all=True)
        return web.json_response(
            {
                "ok": True,
                "restored_ids": restored,
                "hidden_count": len(engine.transcript.hidden_sessions),
            }
        )

    async def handle_session_tag(request: web.Request) -> web.Response:
        data = await request.json()
        sid = str(data.get("session_id", "")).strip()
        tag = str(data.get("tag", "")).strip()
        if not sid:
            return web.json_response({"ok": False, "error": "Thiếu session_id"}, status=400)
        if tag:
            engine.settings.session_tags[sid] = tag[:32]
        else:
            engine.settings.session_tags.pop(sid, None)
        engine.settings.save(engine.settings_path)
        engine.tick_once(force_all=False)
        return web.json_response({"ok": True, "session_id": sid, "tag": tag[:32]})

    async def handle_rename_session(request: web.Request) -> web.Response:
        data = await request.json()
        sid = str(data.get("session_id", "")).strip()
        alias = str(data.get("alias", "")).strip()
        if not sid:
            return web.json_response({"ok": False, "error": "Thiếu session_id"}, status=400)
        if alias:
            engine.settings.session_aliases[sid] = alias
        else:
            engine.settings.session_aliases.pop(sid, None)
        engine.settings.save(engine.settings_path)
        engine.tick_once(force_all=False)
        return web.json_response({"ok": True, "session_id": sid, "alias": alias})

    async def handle_export_json(request: web.Request) -> web.Response:
        sid = request.query.get("session_id", "")
        ledger = engine.transcript.sessions.get(sid) if sid else engine._active_ledger()
        if ledger is None:
            return web.json_response({"error": "Không tìm thấy phiên"}, status=404)
        alias = engine.settings.session_aliases.get(ledger.session_id, "")
        payload = {
            "exported_at": time.time(),
            "session": ledger.summary_dict(alias),
            "latency_profile": build_latency_profile(ledger.steps),
            "steps": [s.to_dict() for s in ledger.steps],
        }
        return web.Response(
            text=json.dumps(payload, ensure_ascii=False, indent=2),
            content_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="kv_cache_hud_{ledger.session_id[:12]}.json"'
            },
        )

    async def handle_handoff(request: web.Request) -> web.Response:
        sid = request.query.get("session_id", "")
        claim = request.query.get("claim", "") == "1"
        ledger = engine.transcript.sessions.get(sid) if sid else engine._active_ledger()
        alias = engine.settings.session_aliases.get(ledger.session_id, "") if ledger else ""
        state = engine._latest_state or {}
        active_sess = state.get("active_session") or {}
        hyg = state.get("context_hygiene") if (ledger and active_sess.get("session_id") == ledger.session_id) else None
        md = build_handoff_prompt(ledger, alias=alias, hygiene=hyg)
        claimed = 0
        if claim and ledger is not None:
            claimed = engine.savings.record_handoff_cutloss(
                ledger, md, time.time(), engine.settings.ttl_seconds, engine.settings
            )
            if claimed > 0:
                engine.settings.save(engine.settings_path)
                engine.tick_once(force_all=False)
        return web.json_response(
            {
                "ok": ledger is not None,
                "session_id": ledger.session_id if ledger else "",
                "markdown": md,
                "claimed_saved_tokens": claimed,
            }
        )

    async def handle_reset_savings(_request: web.Request) -> web.Response:
        engine.savings.reset(time.time(), engine.settings)
        engine.settings.save(engine.settings_path)
        state, _ = engine.tick_once(force_all=False)
        return web.json_response({"ok": True, "savings": state["savings"]})

    async def handle_settings(request: web.Request) -> web.Response:
        data = await request.json()
        if "sound_enabled" in data:
            engine.settings.sound_enabled = bool(data["sound_enabled"])
        if "toast_enabled" in data:
            engine.settings.toast_enabled = bool(data["toast_enabled"])
        if "guard_mode" in data and data["guard_mode"] in ("auto", "on", "off"):
            engine.settings.guard_mode = str(data["guard_mode"])
        if "auto_guard_tokens" in data:
            val = int(data["auto_guard_tokens"])
            engine.settings.auto_guard_tokens = max(1000, min(val, 2_000_000))
        engine.settings.save(engine.settings_path)
        state, _ = engine.tick_once(force_all=False)
        return web.json_response({"ok": True, "settings": state["settings"], "guardian": state["guardian"]})

    async def handle_test_alert(_request: web.Request) -> web.Response:
        res = engine.guardian.trigger_test_alert(time.time(), engine.settings)
        return web.json_response({"ok": True, **res})

    async def handle_network_status(_request: web.Request) -> web.Response:
        ka = engine.refresh_keepalive_cache()
        return web.json_response({"ok": True, "keepalive": ka, "network": engine._latest_state.get("network", {})})

    async def handle_keepalive_enable(_request: web.Request) -> web.Response:
        res = apply_keepalive_15s()
        engine.refresh_keepalive_cache()
        return web.json_response(res)

    async def handle_keepalive_restore(_request: web.Request) -> web.Response:
        res = restore_keepalive_default()
        engine.refresh_keepalive_cache()
        return web.json_response(res)

    async def handle_shutdown(_request: web.Request) -> web.Response:
        if on_shutdown is not None:
            loop = asyncio.get_running_loop()
            loop.call_later(0.15, on_shutdown)
        return web.json_response({"ok": True, "shutting_down": on_shutdown is not None})

    async def handle_preflight_check(request: web.Request) -> web.Response:
        data = await request.json()
        text = str(data.get("text") or "")
        model_name = str(data.get("model_name") or "")
        source = str(data.get("source") or "web_sandbox")
        record_event = bool(data.get("record_event", True))
        include_tier_hint = bool(data.get("include_tier_hint", False))
        res = engine.preflight.evaluate(
            text,
            model_name=model_name,
            source=source,
            record_event=record_event,
        )
        if include_tier_hint and res.get("decision") != "BLOCK":
            res["tier_hint"] = str((engine._latest_state.get("tier_advisor") or {}).get("inline_hint") or "")
        return web.json_response({"ok": True, **res})

    async def handle_get_filter_rules(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "config": asdict(engine.preflight.config),
                "recent_events": engine.preflight.recent_events(limit=30),
            }
        )

    async def handle_save_filter_rules(request: web.Request) -> web.Response:
        data = await request.json()
        cfg = engine.preflight.save_config(data if isinstance(data, dict) else {})
        engine.tick_once(force_all=False)
        return web.json_response({"ok": True, "config": asdict(cfg)})

    async def handle_clear_filter_events(_request: web.Request) -> web.Response:
        engine.preflight.clear_events()
        engine.tick_once(force_all=False)
        return web.json_response({"ok": True})

    async def handle_compile_prompt(request: web.Request) -> web.Response:
        data = await request.json()
        if not isinstance(data, dict):
            data = {}
        sid = str(data.get("session_id") or "").strip()
        ledger = engine.transcript.sessions.get(sid) if sid else engine._active_ledger()
        state = engine._latest_state or {}
        fsm_ttl = float((state.get("fsm") or {}).get("ttl_remaining_s", 0.0))
        if ledger is not None:
            s_row = next((s for s in (state.get("sessions") or []) if s.get("session_id") == ledger.session_id), None)
            if s_row is not None:
                fsm_ttl = float(s_row.get("ttl_remaining_s", fsm_ttl))
        raw_targets = data.get("target_files")
        tfiles = [str(x) for x in raw_targets] if isinstance(raw_targets, list) else None
        res = compile_prompt(
            draft=str(data.get("draft") or ""),
            preflight=engine.preflight,
            ledger=ledger,
            workspace_path=str(data.get("workspace_path") or ""),
            model_name=str(data.get("model_name") or ""),
            ttl_remaining_s=fsm_ttl,
            attach_git_status=bool(data.get("attach_git_status", True)),
            attach_symbols=bool(data.get("attach_symbols", True)),
            diet_mode=str(data.get("diet_mode") or "diff_only"),
            target_files=tfiles,
        )
        return web.json_response(res)

    async def handle_customizations(_request: web.Request) -> web.Response:
        custom = engine.refresh_customizations()
        return web.json_response({"ok": True, "customizations": custom})

    async def handle_install_hooks(request: web.Request) -> web.Response:
        data = await request.json()
        enabled = bool(data.get("enabled", True))
        include_tool_guard = bool(data.get("include_tool_guard", True))
        remove = bool(data.get("remove", False))
        res = install_or_toggle_hud_hooks(
            enabled=enabled,
            include_tool_guard=include_tool_guard,
            remove=remove,
            port=engine.bound_port,
        )
        custom = engine.refresh_customizations()
        engine.tick_once(force_all=False)
        return web.json_response({**res, "customizations": custom})

    async def handle_generate_model_rule(request: web.Request) -> web.Response:
        data = await request.json()
        raw_ws = str(data.get("workspace_path") or "").strip()
        ws_path = Path(raw_ws) if raw_ws else engine._resolve_active_workspace_path(engine._active_ledger())
        if ws_path is None or not ws_path.is_dir():
            return web.json_response({"ok": False, "error": "Không xác định được thư mục workspace hợp lệ."}, status=400)
        pname = str(data.get("project_name") or ws_path.name)
        if bool(data.get("preview_only", False)):
            return web.json_response(
                {
                    "ok": True,
                    "path": str(ws_path / ".agents" / "rules" / "model-strategy.md"),
                    "content": render_model_strategy_rule(ws_path, project_name=pname),
                }
            )
        res = write_workspace_model_strategy_rule(ws_path, project_name=pname)
        custom = engine.refresh_customizations()
        engine.tick_once(force_all=False)
        return web.json_response({**res, "customizations": custom})

    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        engine.ws_clients.add(ws)
        try:
            if not engine._latest_state:
                engine.tick_once(force_all=True)
            await ws.send_str(json.dumps(engine._latest_state, ensure_ascii=False))
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            engine.ws_clients.discard(ws)
        return ws

    bg_task_key = web.AppKey("bg_task", asyncio.Task)

    async def on_startup(_app: web.Application) -> None:
        _app[bg_task_key] = asyncio.create_task(engine.loop())

    async def on_cleanup(_app: web.Application) -> None:
        engine.stop()
        task = _app.get(bg_task_key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for ws in list(engine.ws_clients):
            await ws.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.router.add_get("/", handle_index)
    app.router.add_get("/favicon.ico", handle_favicon)
    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/api/state", handle_state)
    app.router.add_get("/api/sessions", handle_sessions)
    app.router.add_post("/api/select_session", handle_select_session)
    app.router.add_post("/api/rename_session", handle_rename_session)
    app.router.add_post("/api/delete_sessions", handle_delete_sessions)
    app.router.add_post("/api/restore_hidden_sessions", handle_restore_hidden_sessions)
    app.router.add_post("/api/session_tag", handle_session_tag)
    app.router.add_get("/api/export_json", handle_export_json)
    app.router.add_get("/api/handoff", handle_handoff)
    app.router.add_post("/api/reset_savings", handle_reset_savings)
    app.router.add_post("/api/settings", handle_settings)
    app.router.add_post("/api/test_alert", handle_test_alert)
    app.router.add_get("/api/network_status", handle_network_status)
    app.router.add_post("/api/keepalive/enable", handle_keepalive_enable)
    app.router.add_post("/api/keepalive/restore", handle_keepalive_restore)
    app.router.add_post("/api/preflight_check", handle_preflight_check)
    app.router.add_post("/api/compile_prompt", handle_compile_prompt)
    app.router.add_get("/api/filter_rules", handle_get_filter_rules)
    app.router.add_post("/api/filter_rules", handle_save_filter_rules)
    app.router.add_post("/api/filter_events/clear", handle_clear_filter_events)
    app.router.add_get("/api/customizations", handle_customizations)
    app.router.add_post("/api/install_hooks", handle_install_hooks)
    app.router.add_post("/api/generate_model_rule", handle_generate_model_rule)
    app.router.add_post("/api/shutdown", handle_shutdown)
    app.router.add_static("/static", static_dir, show_index=False)

    return app


async def start_hud_server(
    engine: HudEngine,
    host: str = "127.0.0.1",
    preferred_port: int = 3380,
    on_shutdown: Optional[Callable[[], None]] = None,
) -> tuple[web.AppRunner, int]:
    app = build_app(engine, on_shutdown=on_shutdown)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()

    ports = [preferred_port] + [p for p in PORT_SCAN_RANGE if p != preferred_port]
    last_err: Optional[OSError] = None
    for port in ports:
        try:
            site = web.TCPSite(runner, host, port)
            await site.start()
            engine.bound_port = port
            return runner, port
        except OSError as exc:
            last_err = exc
    await runner.cleanup()
    raise OSError(f"Không thể bind cổng trong dải {ports}: {last_err}")


async def run_forever(
    host: str = "127.0.0.1",
    port: int = 3380,
    open_browser: bool = True,
    enable_tray: bool = True,
) -> None:
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def request_shutdown() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(shutdown_event.set)

    engine = HudEngine()
    runner, bound_port = await start_hud_server(
        engine,
        host=host,
        preferred_port=port,
        on_shutdown=request_shutdown,
    )
    url = f"http://{host}:{bound_port}"
    mode_label = "ADMIN" if engine.net_win.is_admin else "USER"
    if sys.stdout is not None:
        print(f"[KV Cache HUD] Running at {url} (mode={mode_label})")

    tray: Optional[HudTrayIcon] = None
    if enable_tray and sys.platform == "win32":
        tray = HudTrayIcon(url=url, mode_label=mode_label, on_quit=request_shutdown)
        tray.start()

    if open_browser:
        webbrowser.open(url)
    try:
        await shutdown_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        if tray is not None:
            tray.stop()
        await runner.cleanup()
