from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set

from .analytics import build_cost_analytics, compute_context_hygiene
from .config import (
    HudSettings,
    default_antigravity_dir,
    project_root_dir,
)
from .customization_scanner import scan_customizations
from .hook_ipc import HookEventTailer, resolve_data_dir, write_hud_snapshot
from .net_probe_win import NetProbeWin
from .net_probe_wsl import NetProbeWsl
from .network_tuner import (
    read_windows_keepalive,
    read_wsl_keepalive,
)
from .preflight_filter import PreflightFilter
from .process_watcher import ProcessWatcher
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
        plugin_mode: bool = True,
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
        self._initial_scan_done = False

        self.net_history: Deque[Dict[str, Any]] = deque(maxlen=80)
        self._retrans_samples: Deque[tuple[float, int]] = deque()
        self._settings_mtime: int = self._stat_mtime_ns(self.settings_path)
        self._rules_mtime: int = self._stat_mtime_ns(self.preflight.config_path)
        self._last_transcript_poll = 0.0
        self._last_wsl_poll = 0.0
        self._last_keepalive_poll = 0.0
        self._last_custom_scan = 0.0
        self._last_analytics_ts = 0.0
        self._last_snapshot_write = 0.0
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
        ttl_s = max(1.0, float(self.settings.ttl_seconds))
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
            elif preset == "expired_idle":
                if not self.settings.auto_follow and sid == self.settings.pinned_session_id:
                    continue
                ttl_rem = max(0.0, ttl_s - max(0.0, now - ledger.last_touch_ts)) if ledger.last_touch_ts > 0 else 0.0
                if ttl_rem <= 0.0:
                    picked.append(sid)
            elif preset == "all_idle":
                if not self.settings.auto_follow and sid == self.settings.pinned_session_id:
                    continue
                picked.append(sid)
        return picked

    def tick_once(self, force_all: bool = False) -> tuple[Dict[str, Any], bool]:
        with self._tick_lock:
            return self._tick_once_unlocked(force_all=force_all)

    @staticmethod
    def _stat_mtime_ns(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns if path.is_file() else 0
        except OSError:
            return 0

    def save_settings(self) -> None:
        with self._tick_lock:
            self.settings.save(self.settings_path)
            self._settings_mtime = self._stat_mtime_ns(self.settings_path)

    def _sync_external_configs_unlocked(self) -> None:
        s_mtime = self._stat_mtime_ns(self.settings_path)
        if s_mtime > 0 and s_mtime != self._settings_mtime:
            self._settings_mtime = s_mtime
            loaded = HudSettings.load(self.settings_path)
            self.settings = loaded
            self.transcript.ttl_seconds = loaded.ttl_seconds
            self.transcript.bloat_threshold = loaded.bloat_threshold_tokens
            self.transcript.miss_ratio_threshold = loaded.cache_miss_ratio_threshold
            self.transcript.miss_min_prev_context = loaded.cache_miss_min_prev_context
            self.transcript.hidden_sessions = {
                str(x) for x in loaded.hidden_session_ids if str(x).strip()
            }
            self.fsm.ttl_seconds = loaded.ttl_seconds
            self.fsm.slow_tpu_seconds = loaded.slow_tpu_seconds
            self.net_wsl.distro = loaded.wsl_distro

        r_mtime = self._stat_mtime_ns(self.preflight.config_path)
        if r_mtime > 0 and r_mtime != self._rules_mtime:
            self._rules_mtime = r_mtime
            self.preflight.reload()

    def _tick_once_unlocked(self, force_all: bool = False) -> tuple[Dict[str, Any], bool]:
        now = time.time()
        self._sync_external_configs_unlocked()
        proc_info = self.proc_watcher.inspect_targets()
        net_snap = self.net_win.poll(now, proc_info)
        self._retrans_samples.append((now, max(0, int(net_snap.get("retrans_delta", 0)))))
        while self._retrans_samples and (now - self._retrans_samples[0][0]) > 10.0:
            self._retrans_samples.popleft()
        net_snap["retrans_window_10s"] = sum(v for _, v in self._retrans_samples)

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
                    self.save_settings()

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
                "ttl_seconds": self.settings.ttl_seconds,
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
            "savings": self.savings.to_dict(
                self.settings,
                dup_read_saved_tokens=self.hook_tailer.dup_read_saved_tokens,
                cmd_diet_saved_tokens=self.hook_tailer.cmd_diet_saved_tokens,
            ),
            "network": {
                **net_snap,
                "keepalive": self._cached_keepalive,
                **({"wsl": self._cached_wsl} if self.settings.environment == "wsl2" else {}),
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
            for s in sessions_list:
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

    async def loop(
        self,
        get_interval_s: Optional[Callable[[bool], float]] = None,
    ) -> None:
        self._running = True
        await asyncio.to_thread(self.tick_once, True)
        while self._running:
            t0 = time.monotonic()
            _, has_urgent = await asyncio.to_thread(self.tick_once, False)
            elapsed = time.monotonic() - t0
            target_sleep = float(get_interval_s(has_urgent)) if get_interval_s is not None else (0.25 if has_urgent else 1.5)
            await asyncio.sleep(max(0.05, target_sleep - elapsed))

    def stop(self) -> None:
        self._running = False
