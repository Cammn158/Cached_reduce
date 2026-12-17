from __future__ import annotations

import subprocess
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple
from xml.sax.saxutils import escape as xml_escape

from .config import HudSettings
from .step_fsm import PHASE_THINKING, PHASE_TOOL, PHASE_UPLOAD_TTFB
from .transcript_watcher import SessionLedger

WIN10_POWERSHELL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
TTL_BASIS_NOTE = "configurable_heuristic_not_tpu_hbm_telemetry"


def _bounded_od_add(od: OrderedDict[str, Any], key: Any, value: Any = True, max_size: int = 400) -> None:
    if key in od:
        od.move_to_end(key)
        od[key] = value
        return
    od[key] = value
    while len(od) > max_size:
        od.popitem(last=False)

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


def _ledger_has_swarm_tools(ledger: SessionLedger) -> bool:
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


def _is_session_alert_suppressed(
    ledger: SessionLedger,
    fsm_out: Optional[Dict[str, object]] = None,
    active_children_count: int = 0,
) -> bool:
    phase = str((fsm_out or {}).get("phase", ""))
    if phase in (PHASE_UPLOAD_TTFB, PHASE_THINKING, PHASE_TOOL):
        return True
    if ledger.pending_hint in ("WAITING_TPU", "TOOL_LOCAL"):
        return True
    if int(ledger.nesting_depth) > 0 or bool(ledger.parent_session_id):
        return True
    if active_children_count > 0:
        return True
    if ledger.not_fully_idle and _ledger_has_swarm_tools(ledger):
        return True
    return False


def play_os_alert_sound(level: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winsound
    except ImportError:
        return False

    patterns = {
        "INFO": ((660, 120),),
        "WARNING": ((880, 150), (1046, 180)),
        "CRITICAL": ((520, 220), (440, 220), (392, 260)),
        "TEST": ((784, 110), (1046, 160)),
    }
    tones = patterns.get(level, ((784, 120),))

    def _worker() -> None:
        for freq, dur in tones:
            try:
                winsound.Beep(freq, dur)
            except RuntimeError:
                break

    threading.Thread(target=_worker, daemon=True).start()
    return True


def classify_cache_miss(
    prev_context: int,
    cache_read: int,
    gap_s: float,
    model_changed: bool,
    endpoint_switched: bool,
    ttl_seconds: float = 300.0,
    ratio_threshold: float = 0.50,
    min_prev_context: int = 10000,
) -> str:
    if prev_context < min_prev_context:
        return ""
    if cache_read >= prev_context * ratio_threshold:
        return ""
    if model_changed:
        return "MODEL_CHANGE"
    if gap_s >= ttl_seconds:
        return "TTL_TIMEOUT"
    if endpoint_switched:
        return "SOCKET_ENDPOINT_SWITCH"
    return "CONTEXT_TRUNCATION_OR_RESET"


def diagnose_network_health(phase: str, total_tpu_wait_s: float, net_snap: Dict[str, object]) -> Dict[str, str]:
    if phase not in (PHASE_UPLOAD_TTFB, PHASE_THINKING) or total_tpu_wait_s < 45.0:
        return {"status": "NORMAL", "detail": ""}

    if not bool(net_snap.get("estats_enabled", False)):
        return {
            "status": "UNAVAILABLE_USER_MODE",
            "detail": (
                "Chế độ User thường không đọc được EStats TCP kernel trên Windows "
                "(không đánh giá được stall socket nếu không chạy quyền Administrator)."
            ),
        }

    estab = int(net_snap.get("established_count", 0))
    stalled = int(net_snap.get("stalled_socket_count", 0))
    retrans_delta = int(net_snap.get("retrans_delta", 0))
    retrans_window = int(net_snap.get("retrans_window_10s", retrans_delta))
    rtt_ms = float(net_snap.get("smoothed_rtt_ms", 0.0))

    if estab == 0 or stalled > 0 or retrans_window >= 5 or rtt_ms >= 1500.0:
        return {
            "status": "NETWORK_STALL_SUSPECTED",
            "detail": (
                f"Phát hiện dấu hiệu đứt/nghẽn TCP cục bộ (Estab={estab}, Stalled={stalled}, "
                f"Retrans 10s={retrans_window}, RTT={rtt_ms:.0f}ms). Cân nhắc hủy và gửi lại trước khi hết TTL cấu hình."
            ),
        }
    return {
        "status": "HEALTHY_TPU_THINKING",
        "detail": (
            f"Không phát hiện bất thường TCP cục bộ (Estab={estab}, RTT={rtt_ms:.0f}ms, Retrans 10s={retrans_window}) — "
            "trạng thái TPU từ xa không quan sát trực tiếp được."
        ),
    }


def send_windows_toast(title: str, body: str) -> bool:
    if sys.platform != "win32":
        return False
    safe_title = xml_escape(str(title or "")).replace("'", "''")
    safe_body = xml_escape(str(body or "")).replace("'", "''")
    safe_aumid = WIN10_POWERSHELL_AUMID.replace("'", "''")
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $tpl.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($tpl.CreateTextNode('{safe_title}')) > $null; "
        f"$nodes.Item(1).AppendChild($tpl.CreateTextNode('{safe_body}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{safe_aumid}').Show($toast)"
    )
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except OSError:
        return False


class QuotaGuardian:
    def __init__(self, enable_os_toast: bool = True) -> None:
        self.enable_os_toast = enable_os_toast
        self._alerted_milestones: OrderedDict[str, Set[int]] = OrderedDict()
        self._seen_warm_cycles: OrderedDict[str, bool] = OrderedDict()
        self._claimed_rescues: OrderedDict[str, bool] = OrderedDict()
        self._recent_alerts: List[Dict[str, Any]] = []
        self._initialized: bool = False

    def _evict_if_needed(self) -> None:
        while len(self._alerted_milestones) > 250:
            self._alerted_milestones.popitem(last=False)
        while len(self._seen_warm_cycles) > 400:
            self._seen_warm_cycles.popitem(last=False)
        while len(self._claimed_rescues) > 250:
            self._claimed_rescues.popitem(last=False)

    def consume_cycle_rescue(self, session_id: str, prev_touch_ts: float) -> bool:
        cycle_key = f"{session_id}:{int(prev_touch_ts)}"
        if cycle_key in self._claimed_rescues:
            return False
        milestones = self._alerted_milestones.get(cycle_key)
        if not milestones or not (milestones & {90, 30}):
            return False
        _bounded_od_add(self._claimed_rescues, cycle_key, True, max_size=250)
        return True

    def _check_session_guard(
        self,
        now: float,
        ledger: SessionLedger,
        ttl: float,
        settings: HudSettings,
        allow_expired_alert: bool,
        alias: str = "",
        fsm_out: Optional[Dict[str, object]] = None,
        active_children_count: int = 0,
    ) -> tuple[bool, str, Optional[Dict[str, Any]]]:
        last_step = ledger.steps[-1] if ledger.steps else None
        current_context = last_step.context_tokens if last_step else 0

        if settings.guard_mode == "on":
            guard_active = True
            guard_reason = "Bật thủ công (ON)"
        elif settings.guard_mode == "off":
            guard_active = False
            guard_reason = "Tắt thủ công (OFF)"
        else:
            guard_active = current_context >= settings.auto_guard_tokens
            guard_reason = (
                f"Tự kích hoạt (>= {settings.auto_guard_tokens // 1000}k token)"
                if guard_active
                else f"Chờ ngưỡng {settings.auto_guard_tokens // 1000}k token"
            )

        if not guard_active or current_context <= 0 or ledger.last_touch_ts <= 0:
            return guard_active, guard_reason, None

        cycle_key = f"{ledger.session_id}:{int(ledger.last_touch_ts)}"
        self._evict_if_needed()
        if ttl > 0.0:
            _bounded_od_add(self._seen_warm_cycles, cycle_key, True, max_size=400)

        if _is_session_alert_suppressed(ledger, fsm_out=fsm_out, active_children_count=active_children_count):
            return guard_active, guard_reason, None

        if cycle_key in self._alerted_milestones:
            self._alerted_milestones.move_to_end(cycle_key)
            fired = self._alerted_milestones[cycle_key]
        else:
            fired = set()
            self._alerted_milestones[cycle_key] = fired
        session_title = alias or ledger.title or ledger.agent_name or ledger.session_id[:12]
        project_name = ledger.project_name or ""
        prefix = f"[{project_name} · {session_title}] " if project_name and project_name != "Chưa gắn dự án" else f"[{session_title}] "

        milestone: Optional[int] = None
        level = ""
        title = ""
        msg = ""

        if ttl <= 0.0 and 0 not in fired:
            if allow_expired_alert:
                milestone = 0
                level = "CRITICAL"
                title = f"{prefix}KV Cache {current_context // 1000}k ước tính đã hết TTL"
                msg = (
                    f"TTL cấu hình ({int(settings.ttl_seconds)}s) đã về 00:00. Tin nhắn mới có thể nạp lại {current_context:,} Fresh token. "
                    "Dùng Handoff để mở phiên gọn nhẹ."
                )
            else:
                # Startup pre-expired sessions are silenced so they never emit CRITICAL alert storms.
                fired.add(0)
        elif 0.0 < ttl <= 30.0 and 30 not in fired:
            milestone = 30
            level = "WARNING"
            title = f"{prefix}Còn {int(ttl)}s theo bộ đếm TTL {current_context // 1000}k Cache"
            msg = "Gửi bước tiếp theo để reset đồng hồ TTL cấu hình."
        elif 30.0 < ttl <= 90.0 and 90 not in fired:
            milestone = 90
            level = "INFO"
            title = f"{prefix}Bộ đếm TTL đang nguội — còn {int(ttl)}s"
            msg = f"Ước tính {current_context:,} token theo bộ đếm heuristic ({int(settings.ttl_seconds)}s)."

        if milestone is None:
            return guard_active, guard_reason, None

        fired.add(milestone)
        triggered_alert = {
            "id": f"{cycle_key}:{milestone}",
            "ts": now,
            "milestone": milestone,
            "level": level,
            "title": title,
            "message": msg,
            "session_id": ledger.session_id,
            "session_title": session_title,
            "project_name": project_name,
        }
        self._recent_alerts.append(triggered_alert)
        if len(self._recent_alerts) > 30:
            self._recent_alerts.pop(0)
        if self.enable_os_toast and settings.toast_enabled and milestone in (30, 0):
            send_windows_toast(title, msg)
        if self.enable_os_toast and settings.sound_enabled and milestone in (90, 30, 0):
            play_os_alert_sound(level)
        return guard_active, guard_reason, triggered_alert

    def evaluate(
        self,
        now: float,
        ledger: Optional[SessionLedger],
        fsm_out: Dict[str, object],
        net_snap: Dict[str, object],
        settings: HudSettings,
    ) -> Dict[str, Any]:
        last_step = ledger.steps[-1] if (ledger and ledger.steps) else None
        current_context = last_step.context_tokens if last_step else 0
        ttl = float(fsm_out.get("ttl_remaining_s", 0.0))
        phase = str(fsm_out.get("phase", ""))
        total_tpu_wait = float(fsm_out.get("total_tpu_wait_s", 0.0))
        net_diag = diagnose_network_health(phase, total_tpu_wait, net_snap)

        if ledger is None:
            guard_active = settings.guard_mode == "on"
            guard_reason = "Bật thủ công (ON)" if guard_active else "Chờ phiên hoạt động"
            triggered_alert = None
        else:
            guard_active, guard_reason, triggered_alert = self._check_session_guard(
                now=now,
                ledger=ledger,
                ttl=ttl,
                settings=settings,
                allow_expired_alert=True,
                fsm_out=fsm_out,
                active_children_count=0,
            )

        return {
            "guard_active": guard_active,
            "guard_mode": settings.guard_mode,
            "auto_guard_tokens": settings.auto_guard_tokens,
            "guard_reason": guard_reason,
            "ttl_basis": TTL_BASIS_NOTE,
            "break_even_loss_tokens": current_context if ttl <= 0.0 else 0,
            "potential_loss_tokens": current_context,
            "network_diagnosis": net_diag,
            "triggered_alert": triggered_alert,
            "recent_alerts": list(self._recent_alerts[-5:]),
        }

    def evaluate_all(
        self,
        now: float,
        sessions: Dict[str, SessionLedger],
        fsm_by_sid: Dict[str, Dict[str, object]],
        active_sid: str,
        net_snap: Dict[str, object],
        settings: HudSettings,
        aliases: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        is_startup_pass = not self._initialized
        self._initialized = True
        aliases = aliases or {}
        active_ledger = sessions.get(active_sid) if active_sid else None
        active_fsm = fsm_by_sid.get(active_sid, {}) if active_sid else {}
        phase = str(active_fsm.get("phase", ""))
        total_tpu_wait = float(active_fsm.get("total_tpu_wait_s", 0.0))
        net_diag = diagnose_network_health(phase, total_tpu_wait, net_snap)

        ordered = sorted(
            sessions.values(),
            key=lambda s: float(fsm_by_sid.get(s.session_id, {}).get("ttl_remaining_s", 0.0)),
        )

        triggered_alerts: List[Dict[str, Any]] = []
        any_guard_active = False
        guarded_warm_count = 0
        at_risk_context = 0
        active_guard_reason = f"Chờ ngưỡng {settings.auto_guard_tokens // 1000}k token"

        active_children_by_parent: Dict[str, int] = {}
        for child in sessions.values():
            pid = child.parent_session_id
            if not pid:
                continue
            c_phase = str(fsm_by_sid.get(child.session_id, {}).get("phase", ""))
            child_active = bool(
                child.is_running
                or child.not_fully_idle
                or child.pending_hint in ("WAITING_TPU", "TOOL_LOCAL")
                or c_phase in (PHASE_UPLOAD_TTFB, PHASE_THINKING, PHASE_TOOL)
            )
            if child_active:
                active_children_by_parent[pid] = active_children_by_parent.get(pid, 0) + 1

        for ledger in ordered:
            f_out = fsm_by_sid.get(ledger.session_id, {})
            ttl = float(f_out.get("ttl_remaining_s", 0.0))
            ctx = ledger.steps[-1].context_tokens if ledger.steps else 0
            cycle_key = f"{ledger.session_id}:{int(ledger.last_touch_ts)}"
            recently_expired = (
                ledger.last_touch_ts > 0
                and (now - ledger.last_touch_ts) <= (settings.ttl_seconds + 120.0)
            )
            allow_expired = False if (is_startup_pass and ttl <= 0.0) else (
                (cycle_key in self._seen_warm_cycles) or recently_expired
            )

            g_active, g_reason, alert = self._check_session_guard(
                now=now,
                ledger=ledger,
                ttl=ttl,
                settings=settings,
                allow_expired_alert=allow_expired,
                alias=aliases.get(ledger.session_id, ""),
                fsm_out=f_out,
                active_children_count=active_children_by_parent.get(ledger.session_id, 0),
            )
            if g_active:
                any_guard_active = True
                if ttl > 0.0 and ctx > 0:
                    guarded_warm_count += 1
                    at_risk_context += ctx
            if ledger.session_id == active_sid:
                active_guard_reason = g_reason
            if alert is not None:
                triggered_alerts.append(alert)

        active_ctx = (active_ledger.steps[-1].context_tokens if (active_ledger and active_ledger.steps) else 0)
        active_ttl = float(active_fsm.get("ttl_remaining_s", 0.0))
        primary_alert = triggered_alerts[0] if triggered_alerts else None
        if any_guard_active and settings.guard_mode == "auto":
            active_guard_reason = f"Đang canh {guarded_warm_count} phiên ấm (>= {settings.auto_guard_tokens // 1000}k)"
        elif settings.guard_mode == "on":
            active_guard_reason = f"Bật thủ công — {guarded_warm_count} phiên ấm"
        elif settings.guard_mode == "off":
            active_guard_reason = "Tắt thủ công (OFF)"

        return {
            "guard_active": any_guard_active or (settings.guard_mode == "on"),
            "guard_mode": settings.guard_mode,
            "auto_guard_tokens": settings.auto_guard_tokens,
            "guard_reason": active_guard_reason,
            "ttl_basis": TTL_BASIS_NOTE,
            "break_even_loss_tokens": active_ctx if active_ttl <= 0.0 else 0,
            "potential_loss_tokens": at_risk_context or active_ctx,
            "network_diagnosis": net_diag,
            "triggered_alert": primary_alert,
            "triggered_alerts": triggered_alerts,
            "recent_alerts": list(self._recent_alerts[-8:]),
            "monitored_sessions_count": len(sessions),
            "guarded_warm_count": guarded_warm_count,
            "at_risk_context_tokens": at_risk_context,
        }

    def trigger_test_alert(self, now: float, settings: HudSettings) -> Dict[str, Any]:
        alert = {
            "id": f"test:{int(now * 1000)}",
            "ts": now,
            "milestone": -1,
            "level": "TEST",
            "title": "Test Chuông & Thông Báo Thành Công",
            "message": "Cảnh báo âm thanh Web Audio và Windows Toast đang hoạt động bình thường.",
        }
        toast_sent = False
        sound_played = False
        if self.enable_os_toast and settings.toast_enabled:
            toast_sent = send_windows_toast(alert["title"], alert["message"])
        if self.enable_os_toast and settings.sound_enabled:
            sound_played = play_os_alert_sound("TEST")
        self._recent_alerts.append(alert)
        if len(self._recent_alerts) > 20:
            self._recent_alerts.pop(0)
        return {"alert": alert, "toast_dispatched": toast_sent, "sound_played": sound_played}


@dataclass
class SavingsTracker:
    started_ts: float
    run_observed_cache_read_tokens: int = 0
    run_observed_fresh_input_tokens: int = 0
    run_observed_output_tokens: int = 0
    run_live_cache_tokens: int = 0
    run_guard_rescued_tokens: int = 0
    run_handoff_rescued_tokens: int = 0
    run_modeled_handoff_tokens: int = 0
    run_live_steps: int = 0
    _claimed_handoffs: OrderedDict[str, bool] = field(default_factory=OrderedDict)
    _seen_step_keys: OrderedDict[Tuple[str, int, float], bool] = field(default_factory=OrderedDict)

    def record_live_updates(
        self,
        sessions: Dict[str, SessionLedger],
        updated_steps: Dict[str, list],
        guardian: QuotaGuardian,
        settings: HudSettings,
    ) -> bool:
        if not updated_steps:
            return False
        changed = False
        for sid, new_steps in updated_steps.items():
            s_ledger = sessions.get(sid)
            if not s_ledger:
                continue
            step_pos_by_id = {id(st): idx for idx, st in enumerate(s_ledger.steps)}
            for rec in new_steps:
                skey = (sid, int(rec.step_index), round(float(rec.timestamp or 0.0), 3))
                if skey in self._seen_step_keys:
                    continue
                self._seen_step_keys[skey] = True
                while len(self._seen_step_keys) > 4096:
                    self._seen_step_keys.popitem(last=False)

                changed = True
                pos = step_pos_by_id.get(id(rec), max(0, len(s_ledger.steps) - 1))
                prev_ts = s_ledger.steps[pos - 1].timestamp if pos > 0 else 0.0
                self.run_live_steps += 1
                settings.lifetime_live_steps += 1

                if rec.cache_read_tokens > 0:
                    self.run_observed_cache_read_tokens += rec.cache_read_tokens
                    self.run_live_cache_tokens += rec.cache_read_tokens
                    settings.lifetime_observed_cache_read_tokens += rec.cache_read_tokens
                    if not rec.is_cache_miss and prev_ts > 0 and guardian.consume_cycle_rescue(sid, prev_ts):
                        self.run_guard_rescued_tokens += rec.cache_read_tokens
                        settings.lifetime_guard_rescued_tokens += rec.cache_read_tokens
                        settings.lifetime_saved_tokens += rec.cache_read_tokens
                if rec.input_tokens > 0:
                    self.run_observed_fresh_input_tokens += rec.input_tokens
                    settings.lifetime_observed_fresh_input_tokens += rec.input_tokens
                if rec.output_tokens > 0:
                    self.run_observed_output_tokens += rec.output_tokens
                    settings.lifetime_observed_output_tokens += rec.output_tokens
        return changed

    def record_handoff_rescue(
        self,
        ledger: Optional[SessionLedger],
        handoff_md: str,
        now: float,
        ttl_seconds: float,
        settings: HudSettings,
        shadow_tax_tokens: int = 0,
        confirmed: bool = True,
    ) -> int:
        if ledger is None or not ledger.steps or ledger.last_touch_ts <= 0:
            return 0
        ttl_rem = max(0.0, ttl_seconds - max(0.0, now - ledger.last_touch_ts))
        if ttl_rem > 0.0:
            return 0
        # Deduplicate cut-loss savings across runs using persisted claimed_handoff_cycles.
        hkey = f"{ledger.session_id}:{int(ledger.last_touch_ts)}"
        if hkey in self._claimed_handoffs or hkey in settings.claimed_handoff_cycles:
            return 0
        est_handoff = max(100, len(handoff_md) // 4)
        tax_baseline = max(0, int(shadow_tax_tokens))
        saved = max(0, ledger.steps[-1].context_tokens - est_handoff - tax_baseline)
        if saved <= 0:
            return 0
        if not confirmed:
            return saved
        _bounded_od_add(self._claimed_handoffs, hkey, True, max_size=200)
        settings.claimed_handoff_cycles.append(hkey)
        if len(settings.claimed_handoff_cycles) > 100:
            settings.claimed_handoff_cycles = settings.claimed_handoff_cycles[-100:]
        self.run_handoff_rescued_tokens += saved
        self.run_modeled_handoff_tokens += saved
        settings.lifetime_handoff_rescued_tokens += saved
        settings.lifetime_modeled_handoff_tokens += saved
        settings.lifetime_saved_tokens += saved
        return saved

    def record_handoff_cutloss(
        self,
        ledger: Optional[SessionLedger],
        handoff_md: str,
        now: float,
        ttl_seconds: float,
        settings: HudSettings,
        shadow_tax_tokens: int = 0,
        confirmed: bool = True,
    ) -> int:
        return self.record_handoff_rescue(
            ledger=ledger,
            handoff_md=handoff_md,
            now=now,
            ttl_seconds=ttl_seconds,
            settings=settings,
            shadow_tax_tokens=shadow_tax_tokens,
            confirmed=confirmed,
        )

    def reset(self, now: float, settings: HudSettings) -> None:
        self.started_ts = now
        self.run_observed_cache_read_tokens = 0
        self.run_observed_fresh_input_tokens = 0
        self.run_observed_output_tokens = 0
        self.run_live_cache_tokens = 0
        self.run_guard_rescued_tokens = 0
        self.run_handoff_rescued_tokens = 0
        self.run_modeled_handoff_tokens = 0
        self.run_live_steps = 0
        self._claimed_handoffs.clear()
        self._seen_step_keys.clear()
        settings.lifetime_saved_tokens = 0
        settings.lifetime_guard_rescued_tokens = 0
        settings.lifetime_handoff_rescued_tokens = 0
        settings.lifetime_modeled_handoff_tokens = 0
        settings.lifetime_observed_cache_read_tokens = 0
        settings.lifetime_observed_fresh_input_tokens = 0
        settings.lifetime_observed_output_tokens = 0
        settings.lifetime_live_steps = 0
        settings.claimed_handoff_cycles = []

    def to_dict(
        self,
        settings: HudSettings,
        dup_read_saved_tokens: int = 0,
        cmd_diet_saved_tokens: int = 0,
    ) -> Dict[str, Any]:
        run_attributed_saved = self.run_guard_rescued_tokens + self.run_modeled_handoff_tokens
        lifetime_attributed_saved = (
            int(settings.lifetime_guard_rescued_tokens) + int(settings.lifetime_modeled_handoff_tokens)
        )
        return {
            "hud_started_ts": self.started_ts,
            "run_total_saved_tokens": run_attributed_saved,
            "run_live_cache_tokens": self.run_live_cache_tokens,
            "run_guard_rescued_tokens": self.run_guard_rescued_tokens,
            "run_handoff_rescued_tokens": self.run_handoff_rescued_tokens,
            "run_modeled_handoff_tokens": self.run_modeled_handoff_tokens,
            "run_live_steps": self.run_live_steps,
            "lifetime_saved_tokens": lifetime_attributed_saved,
            "lifetime_guard_rescued_tokens": settings.lifetime_guard_rescued_tokens,
            "lifetime_handoff_rescued_tokens": settings.lifetime_handoff_rescued_tokens,
            "lifetime_modeled_handoff_tokens": settings.lifetime_modeled_handoff_tokens,
            "lifetime_observed_cache_read_tokens": settings.lifetime_observed_cache_read_tokens,
            "lifetime_live_steps": settings.lifetime_live_steps,
            "observed_cache_read_tokens": {
                "run": self.run_observed_cache_read_tokens,
                "lifetime": settings.lifetime_observed_cache_read_tokens,
                "provenance": "observed_provider_telemetry",
                "claimed_as_kenshield_savings": False,
            },
            "observed_fresh_input_tokens": {
                "run": self.run_observed_fresh_input_tokens,
                "lifetime": settings.lifetime_observed_fresh_input_tokens,
                "provenance": "observed_provider_telemetry",
            },
            "observed_output_tokens": {
                "run": self.run_observed_output_tokens,
                "lifetime": settings.lifetime_observed_output_tokens,
                "provenance": "observed_provider_telemetry",
            },
            "guard_event_metrics": {
                "ttl_warning_followup_tokens": {
                    "tokens": int(settings.lifetime_guard_rescued_tokens),
                    "run_tokens": self.run_guard_rescued_tokens,
                    "formula": "sum(cache_read_tokens on warm follow-up immediately after 30s/90s TTL alert)",
                    "provenance": "correlated_guard_event",
                    "caveat": "Correlated with prior TTL alert; does not prove causality.",
                },
                "dup_read_blocked_est_tokens": {
                    "tokens": int(dup_read_saved_tokens),
                    "formula": "sum(blocked_slice_bytes // 4)",
                    "provenance": "hook_prevention_estimate",
                    "caveat": "Heuristic ~4 bytes/token estimate of blocked repeat reads.",
                },
                "cmd_diet_compressed_est_tokens": {
                    "tokens": int(cmd_diet_saved_tokens),
                    "formula": "sum((raw_bytes - compressed_bytes) // 4)",
                    "provenance": "wrapper_compression_estimate",
                    "caveat": "Byte-to-token ~4:1 estimate of truncated command output lines.",
                },
            },
            "modeled_handoff_opportunity_tokens": {
                "run": self.run_modeled_handoff_tokens,
                "lifetime": settings.lifetime_modeled_handoff_tokens,
                "provenance": "modeled_baseline_comparison",
                "caveat": "Modeled delta: max(0, context_tokens - handoff_prompt - shadow_tax).",
            },
        }
