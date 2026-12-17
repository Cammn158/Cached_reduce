from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .transcript_watcher import SessionLedger, StepRecord

PHASE_IDLE = "IDLE_COOLING"
PHASE_TOOL = "TOOL_LOCAL"
PHASE_UPLOAD_TTFB = "UPLOAD_WAIT_TTFB"
PHASE_THINKING = "TPU_THINKING_STREAM"
PHASE_DISPATCH = "DISPATCH_COMMIT"

CONTROL_FRAME_FILTER_BYTES = 320
UPLOAD_TRIGGER_BYTES = 1024
TOOL_IDLE_TIMEOUT_S = 30.0


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (len(sorted_vals) - 1) * pct
    lo = int(rank)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = rank - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def classify_ttl_temp(ttl_remaining: float) -> str:
    if ttl_remaining <= 0.0:
        return "EVAPORATED"
    if ttl_remaining <= 60.0:
        return "CRITICAL"
    if ttl_remaining <= 180.0:
        return "COOLING"
    return "WARM"


def build_latency_profile(steps: List[StepRecord]) -> Dict[str, Any]:
    if not steps:
        return {
            "last_step_s": 0.0,
            "p50_s": 0.0,
            "p95_s": 0.0,
            "avg_ttfb_s": 0.0,
            "avg_thinking_gen_s": 0.0,
            "avg_tok_per_s": 0.0,
            "last_tok_per_s": 0.0,
            "hit_avg_s": 0.0,
            "miss_avg_s": 0.0,
            "miss_count": 0,
            "hit_count": 0,
            "last_breakdown": {
                "ttfb_s": 0.0,
                "thinking_gen_s": 0.0,
                "monitor_s": 0.0,
                "tool_local_s": 0.0,
                "total_s": 0.0,
            },
        }

    totals = sorted(s.total_latency_s for s in steps)
    ttfbs = [s.ttfb_s for s in steps if s.ttfb_s > 0]
    gens = [s.thinking_gen_s for s in steps if s.thinking_gen_s > 0]
    speeds = [s.tok_per_s for s in steps if s.tok_per_s > 0]
    hits = [s.total_latency_s for s in steps if not s.is_cache_miss]
    misses = [s.total_latency_s for s in steps if s.is_cache_miss]
    last = steps[-1]

    return {
        "last_step_s": round(last.total_latency_s, 1),
        "p50_s": round(_percentile(totals, 0.50), 1),
        "p95_s": round(_percentile(totals, 0.95), 1),
        "avg_ttfb_s": round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else 0.0,
        "avg_thinking_gen_s": round(sum(gens) / len(gens), 1) if gens else 0.0,
        "avg_tok_per_s": round(sum(speeds) / len(speeds), 1) if speeds else 0.0,
        "last_tok_per_s": round(last.tok_per_s, 1),
        "hit_avg_s": round(sum(hits) / len(hits), 1) if hits else 0.0,
        "miss_avg_s": round(sum(misses) / len(misses), 1) if misses else 0.0,
        "miss_count": len(misses),
        "hit_count": len(hits),
        "last_breakdown": {
            "ttfb_s": round(last.ttfb_s, 2),
            "thinking_gen_s": round(last.thinking_gen_s, 2),
            "monitor_s": round(last.monitor_s, 2),
            "tool_local_s": round(last.tool_local_s, 2),
            "total_s": round(last.total_latency_s, 2),
        },
    }


@dataclass
class ActivePhaseState:
    session_id: str = ""
    phase: str = PHASE_IDLE
    phase_started_ts: float = 0.0
    cycle_started_ts: float = 0.0
    tool_elapsed_s: float = 0.0
    ttfb_elapsed_s: float = 0.0
    thinking_elapsed_s: float = 0.0
    ack_confirmed: bool = False
    saw_upload_bytes: bool = False
    upload_bytes_accum: int = 0
    acked_bytes_accum: int = 0
    stream_bytes_accum: int = 0
    active_tools: List[str] = field(default_factory=list)
    endpoint_switched_in_cycle: bool = False
    dispatch_flash_until: float = 0.0
    last_endpoint_ip: str = ""


class StepLifecycleFSM:
    def __init__(self, ttl_seconds: float = 300.0, slow_tpu_seconds: float = 90.0) -> None:
        self.ttl_seconds = ttl_seconds
        self.slow_tpu_seconds = slow_tpu_seconds
        self.states: Dict[str, ActivePhaseState] = {}
        self.state = ActivePhaseState()

    def _init_state_for_session(self, ledger: SessionLedger, now: float) -> ActivePhaseState:
        st = ActivePhaseState(session_id=ledger.session_id)
        if ledger.pending_hint == "TOOL_LOCAL":
            st.phase = PHASE_TOOL
            st.phase_started_ts = ledger.pending_hint_ts or now
            st.cycle_started_ts = st.phase_started_ts
            st.active_tools = list(ledger.pending_tools)
        elif ledger.pending_hint == "WAITING_TPU" and (
            ledger.not_fully_idle or ledger.db_status == "CASCADE_RUN_STATUS_RUNNING"
        ):
            st.phase = PHASE_UPLOAD_TTFB
            st.phase_started_ts = ledger.pending_hint_ts or now
            st.cycle_started_ts = st.phase_started_ts
        else:
            st.phase = PHASE_IDLE
            st.phase_started_ts = now
        self.states[ledger.session_id] = st
        return st

    def _empty_output(self, net_snap: Dict[str, object]) -> Dict[str, object]:
        estats = bool(net_snap.get("estats_enabled", False))
        return {
            "phase": PHASE_IDLE,
            "phase_elapsed_s": 0.0,
            "tool_elapsed_s": 0.0,
            "ttfb_elapsed_s": 0.0,
            "thinking_elapsed_s": 0.0,
            "total_tpu_wait_s": 0.0,
            "ack_confirmed": False,
            "is_slow_tpu": False,
            "ttl_remaining_s": 0.0,
            "ttl_temp": "EVAPORATED",
            "active_tools": [],
            "upload_bytes": 0,
            "stream_bytes": 0,
            "endpoint_ip": str(net_snap.get("active_remote_ip", "")),
            "dispatch_active": False,
            "transcript_phase": PHASE_IDLE,
            "transcript_last_event_ts": 0.0,
            "inferred_network_phase": PHASE_IDLE if estats else "unavailable",
            "telemetry_confidence": "kernel_estats" if estats else "transcript_only",
            "net_attribution": str(net_snap.get("net_attribution") or ("single_session" if estats else "unavailable")),
        }

    def update(
        self,
        now: float,
        ledger: Optional[SessionLedger],
        new_steps: List[StepRecord],
        net_snap: Dict[str, object],
        proc_info: Dict[str, object],
        hook_signals: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, object]:
        if ledger is None:
            return self._empty_output(net_snap)

        st = self.states.get(ledger.session_id)
        if st is None:
            st = self._init_state_for_session(ledger, now)
        self.state = st
        delta_out = int(net_snap.get("delta_out_bytes", 0))
        delta_in = int(net_snap.get("delta_in_bytes", 0))
        delta_acked = int(net_snap.get("delta_acked_bytes", 0))
        estats = bool(net_snap.get("estats_enabled", False))
        ack_pending = bool(net_snap.get("ack_pending", False))
        active_ip = str(net_snap.get("active_remote_ip", ""))
        if active_ip:
            st.last_endpoint_ip = active_ip
        if bool(net_snap.get("endpoint_switched", False)):
            st.endpoint_switched_in_cycle = True

        proc_tools = list(proc_info.get("active_tool_procs", []))
        hook_tools = list((hook_signals or {}).get("active_hook_tools") or [])
        hook_tool_end_ts = float((hook_signals or {}).get("last_tool_end_ts") or 0.0)
        hook_tool_just_ended = hook_tool_end_ts > st.phase_started_ts and not hook_tools
        is_running = ledger.not_fully_idle or ledger.db_status == "CASCADE_RUN_STATUS_RUNNING" or bool(hook_tools)

        # Commit newly flushed PLANNER_RESPONSE steps first.
        if new_steps:
            for idx, rec in enumerate(new_steps):
                is_last = idx == len(new_steps) - 1
                if is_last and st.phase in (PHASE_UPLOAD_TTFB, PHASE_THINKING):
                    measured_ttfb = max(0.0, float(st.ttfb_elapsed_s))
                    measured_gen = max(0.0, float(st.thinking_elapsed_s))
                    rec.ttfb_s = measured_ttfb
                    if measured_gen > 0.0:
                        rec.thinking_gen_s = measured_gen
                    else:
                        rec.thinking_gen_s = max(0.0, float(rec.thinking_gen_s) - measured_ttfb)
                    rec.tok_per_s = (
                        rec.output_tokens / rec.thinking_gen_s
                        if rec.thinking_gen_s >= 0.2 and rec.output_tokens > 0
                        else 0.0
                    )
                    if st.tool_elapsed_s > 0:
                        rec.tool_local_s = st.tool_elapsed_s
                    rec.total_latency_s = max(
                        0.1, rec.tool_local_s + rec.ttfb_s + rec.thinking_gen_s + rec.monitor_s
                    )
                    rec.historical = False
                if active_ip:
                    rec.endpoint_ip = active_ip
                if not rec.historical and rec.is_cache_miss and rec.miss_reason == "UNKNOWN_OR_ENDPOINT_SWITCH":
                    rec.miss_reason = (
                        "SOCKET_ENDPOINT_SWITCH"
                        if st.endpoint_switched_in_cycle
                        else "CONTEXT_TRUNCATION_OR_RESET"
                    )

            st.tool_elapsed_s = 0.0
            st.ttfb_elapsed_s = 0.0
            st.thinking_elapsed_s = 0.0
            st.upload_bytes_accum = 0
            st.acked_bytes_accum = 0
            st.stream_bytes_accum = 0
            st.ack_confirmed = False
            st.saw_upload_bytes = False
            st.endpoint_switched_in_cycle = False
            st.dispatch_flash_until = now + 0.8

            if ledger.pending_hint == "TOOL_LOCAL":
                st.phase = PHASE_TOOL
                st.phase_started_ts = now
                st.cycle_started_ts = now
                st.active_tools = list(ledger.pending_tools) or proc_tools
            else:
                st.phase = PHASE_IDLE
                st.phase_started_ts = now
                st.active_tools = []
        else:
            # Advance live state machine on 100ms telemetry ticks.
            if st.phase == PHASE_IDLE:
                if hook_tools or ledger.pending_hint == "TOOL_LOCAL" or (is_running and proc_tools):
                    st.phase = PHASE_TOOL
                    st.phase_started_ts = now
                    st.cycle_started_ts = now
                    st.active_tools = hook_tools or list(ledger.pending_tools) or proc_tools
                elif ledger.pending_hint == "WAITING_TPU" and is_running:
                    st.phase = PHASE_UPLOAD_TTFB
                    st.phase_started_ts = ledger.pending_hint_ts or now
                    st.cycle_started_ts = st.phase_started_ts
                    st.saw_upload_bytes = delta_out > 0
                    st.upload_bytes_accum = delta_out
                    st.acked_bytes_accum = delta_acked
                elif is_running and delta_out >= UPLOAD_TRIGGER_BYTES:
                    st.phase = PHASE_UPLOAD_TTFB
                    st.phase_started_ts = now
                    st.cycle_started_ts = now
                    st.saw_upload_bytes = True
                    st.upload_bytes_accum = delta_out
                    st.acked_bytes_accum = delta_acked

            elif st.phase == PHASE_TOOL:
                st.tool_elapsed_s = max(0.0, now - st.phase_started_ts)
                if hook_tools or ledger.pending_tools or proc_tools:
                    st.active_tools = hook_tools or list(ledger.pending_tools) or proc_tools
                if hook_tool_just_ended or ledger.pending_hint == "WAITING_TPU" or (
                    not proc_tools and not hook_tools and delta_out >= UPLOAD_TRIGGER_BYTES and st.tool_elapsed_s >= 0.4
                ):
                    st.phase = PHASE_UPLOAD_TTFB
                    st.phase_started_ts = now
                    st.ttfb_elapsed_s = 0.0
                    st.upload_bytes_accum = delta_out
                    st.acked_bytes_accum = delta_acked
                    st.saw_upload_bytes = delta_out > 0
                    st.ack_confirmed = False
                elif (
                    not is_running
                    and not hook_tools
                    and not proc_tools
                    and ledger.pending_hint != "TOOL_LOCAL"
                    and st.tool_elapsed_s >= TOOL_IDLE_TIMEOUT_S
                ):
                    st.phase = PHASE_IDLE
                    st.phase_started_ts = now
                    st.active_tools = []

            elif st.phase == PHASE_UPLOAD_TTFB:
                st.ttfb_elapsed_s = max(0.0, now - st.phase_started_ts)
                st.upload_bytes_accum += delta_out
                st.acked_bytes_accum += delta_acked
                if delta_out > 0:
                    st.saw_upload_bytes = True

                if estats:
                    if (
                        st.saw_upload_bytes
                        and (
                            st.acked_bytes_accum >= max(1, int(st.upload_bytes_accum * 0.8))
                            or (not ack_pending and delta_out == 0)
                        )
                    ) or (ledger.pending_hint == "WAITING_TPU" and st.acked_bytes_accum > 0):
                        st.ack_confirmed = True
                else:
                    st.ack_confirmed = False

                if delta_in > CONTROL_FRAME_FILTER_BYTES:
                    st.phase = PHASE_THINKING
                    st.phase_started_ts = now
                    st.thinking_elapsed_s = 0.0
                    st.stream_bytes_accum = delta_in
                    if estats:
                        st.ack_confirmed = True
                elif not is_running and ledger.pending_hint == "IDLE" and st.ttfb_elapsed_s > 5.0:
                    st.phase = PHASE_IDLE
                    st.phase_started_ts = now

            elif st.phase == PHASE_THINKING:
                st.thinking_elapsed_s = max(0.0, now - st.phase_started_ts)
                st.stream_bytes_accum += delta_in
                if not is_running and ledger.pending_hint == "IDLE" and st.thinking_elapsed_s > 5.0:
                    st.phase = PHASE_IDLE
                    st.phase_started_ts = now

        last_touch = ledger.last_touch_ts
        if last_touch > 0:
            ttl_remaining = max(0.0, self.ttl_seconds - max(0.0, now - last_touch))
        else:
            ttl_remaining = 0.0

        total_tpu_wait = (
            (st.ttfb_elapsed_s + st.thinking_elapsed_s)
            if st.phase in (PHASE_UPLOAD_TTFB, PHASE_THINKING)
            else 0.0
        )
        phase_elapsed = (
            st.tool_elapsed_s
            if st.phase == PHASE_TOOL
            else st.ttfb_elapsed_s
            if st.phase == PHASE_UPLOAD_TTFB
            else st.thinking_elapsed_s
            if st.phase == PHASE_THINKING
            else 0.0
        )

        transcript_phase = (
            PHASE_TOOL
            if (ledger.pending_hint == "TOOL_LOCAL" or bool(hook_tools))
            else (
                PHASE_UPLOAD_TTFB
                if (ledger.pending_hint == "WAITING_TPU" and is_running)
                else PHASE_IDLE
            )
        )
        telemetry_confidence = (
            "kernel_estats"
            if estats
            else ("hooks_and_transcript" if (hook_tools or hook_tool_end_ts > 0.0) else "transcript_only")
        )
        net_attribution = str(net_snap.get("net_attribution") or ("single_session" if estats else "unavailable"))

        return {
            "phase": st.phase,
            "phase_elapsed_s": round(phase_elapsed, 1),
            "tool_elapsed_s": round(st.tool_elapsed_s, 1),
            "ttfb_elapsed_s": round(st.ttfb_elapsed_s, 1),
            "thinking_elapsed_s": round(st.thinking_elapsed_s, 1),
            "total_tpu_wait_s": round(total_tpu_wait, 1),
            "ack_confirmed": st.ack_confirmed,
            "is_slow_tpu": total_tpu_wait >= self.slow_tpu_seconds,
            "ttl_remaining_s": round(ttl_remaining, 1),
            "ttl_temp": classify_ttl_temp(ttl_remaining),
            "active_tools": st.active_tools,
            "upload_bytes": st.upload_bytes_accum,
            "stream_bytes": st.stream_bytes_accum,
            "endpoint_ip": st.last_endpoint_ip,
            "dispatch_active": now < st.dispatch_flash_until,
            "transcript_phase": transcript_phase,
            "transcript_last_event_ts": round(float(ledger.last_event_ts or ledger.last_touch_ts or 0.0), 3),
            "inferred_network_phase": st.phase if estats else "unavailable",
            "telemetry_confidence": telemetry_confidence,
            "net_attribution": net_attribution,
        }

    def update_all(
        self,
        now: float,
        sessions: Dict[str, SessionLedger],
        updated_steps: Dict[str, List[StepRecord]],
        net_snap: Dict[str, object],
        proc_info: Dict[str, object],
        active_sid: str,
        hook_signals_by_sid: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Dict[str, object]]:
        for stale_sid in list(self.states.keys()):
            if stale_sid not in sessions:
                self.states.pop(stale_sid, None)

        estats = bool(net_snap.get("estats_enabled", False))
        signals_map = hook_signals_by_sid or {}
        running_count = sum(
            1
            for sid, l in sessions.items()
            if (
                l.not_fully_idle
                or l.db_status == "CASCADE_RUN_STATUS_RUNNING"
                or bool((signals_map.get(sid) or {}).get("active_hook_tools"))
            )
        )
        multi_running = running_count > 1

        zero_net: Dict[str, object] = {
            "delta_out_bytes": 0,
            "delta_in_bytes": 0,
            "delta_acked_bytes": 0,
            "estats_enabled": estats,
            "ack_pending": False,
            "active_remote_ip": str(net_snap.get("active_remote_ip", "")),
            "endpoint_switched": False,
            "net_attribution": "ambiguous_multi_session" if multi_running else ("single_session" if estats else "unavailable"),
        }
        empty_proc: Dict[str, object] = {"active_tool_procs": []}

        results: Dict[str, Dict[str, object]] = {}
        for sid, ledger in sessions.items():
            new_steps = updated_steps.get(sid, [])
            is_running = (
                ledger.not_fully_idle
                or ledger.db_status == "CASCADE_RUN_STATUS_RUNNING"
                or bool((signals_map.get(sid) or {}).get("active_hook_tools"))
            )
            if multi_running:
                s_net = zero_net
                s_proc = proc_info if sid == active_sid else empty_proc
            elif sid == active_sid:
                s_net = {**net_snap, "net_attribution": "single_session" if estats else "unavailable"}
                s_proc = proc_info
            elif is_running:
                s_net = {**net_snap, "net_attribution": "single_session" if estats else "unavailable"}
                s_proc = empty_proc
            else:
                s_net, s_proc = zero_net, empty_proc
            results[sid] = self.update(
                now,
                ledger,
                new_steps,
                s_net,
                s_proc,
                hook_signals=signals_map.get(sid),
            )

        if active_sid and active_sid in self.states:
            self.state = self.states[active_sid]
        return results
