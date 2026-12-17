from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from .config import default_antigravity_dir

from .hook_ipc import (
    append_hook_event,
    check_and_increment_task_budget,
    check_cold_cache_circuit_breaker,
    check_doom_loop_streak,
    check_duplicate_read,
    compute_prompt_hash,
    consume_unverified_edits,
    get_pre_invocation_eval_state,
    invalidate_all_cached_reads,
    invalidate_cached_read,
    mark_cold_cache_warned,
    mark_post_invocation_seen,
    mark_pre_invocation_evaluated,
    mark_pre_invocation_turn_closed,
    mark_task_turn_closed,
    normalize_tool_signature,
    read_hud_snapshot,
    record_code_edit,
    record_cold_cache_block,
    record_dlp_block,
    record_doom_loop_outcome,
    record_pending_read_cap,
    record_successful_read,
    record_terminal_hook_stop,
    record_verify_pass,
    reset_task_budget_if_new_turn,
    resolve_data_dir,
    resolve_read_target,
    try_trip_cold_cache_circuit_breaker,
)

if TYPE_CHECKING:
    from .preflight_filter import PreflightFilter

_COLD_BYPASS_RE = re.compile(r"^\s*(?:!go\b|/compact\b|/handoff\b)", re.IGNORECASE)
_REREAD_RE = re.compile(r"(?:^|\s)!reread(?=$|\s)", re.IGNORECASE)
_GOAL_MODE_RE = re.compile(
    r"(?:^\s*(?:(?:!go|/[a-zA-Z0-9_-]+)\s+)*/goal(?=$|[\s.,;:!?])|"
    r"(?:^|\r?\n)\s*(?:(?:!go|/[a-zA-Z0-9_-]+)\s+)*/goal(?:\s+/[a-zA-Z0-9_-]+)*\s*(?:$|\r?\n))",
    re.IGNORECASE,
)
_SWARM_PROMPT_RE = re.compile(
    r"(?:^\s*(?:(?:!go|/[a-zA-Z0-9_-]+)\s+)*/(?:swarm|teamwork)(?=$|[\s.,;:!?])|"
    r"(?:^|\r?\n)\s*(?:(?:!go|/[a-zA-Z0-9_-]+)\s+)*/(?:swarm|teamwork)(?:\s+/[a-zA-Z0-9_-]+)*\s*(?:$|\r?\n))",
    re.IGNORECASE,
)
_WAKEUP_SYSTEM_RE = re.compile(
    r"(?:Stop hook blocked termination|\[Message\]|\[board\]|subagent|background task)",
    re.IGNORECASE,
)
_READ_TOOLS = {"read_file", "view_file"}
_WRITE_TOOLS = {"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
_TAIL_INITIAL_BYTES = 8192
_TAIL_MEDIUM_BYTES = 65536
_TAIL_MAX_BYTES = 262144
_VERIFY_SEG_RE = re.compile(
    r"^\s*(?:&\s*)?(?:[\"']?[\w\\/:.-]*(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?[\"']?\s+-m\s+(?:pytest|unittest|mypy|ruff|flake8)\b|"
    r"(?:pytest|vitest|jest|eslint|ruff|mypy|flake8|tsc|make|ninja)\b|"
    r"(?:npm|pnpm|yarn)(?:\.cmd)?\s+(?:test|run\s+(?:test|build|lint|typecheck|check))\b|"
    r"cargo\s+(?:test|build|check|clippy)\b|"
    r"(?:pio|platformio)\s+(?:run|test|check)\b|"
    r"idf\.py\s+build\b|go\s+(?:test|build|vet)\b|cmake\s+--build\b)",
    re.IGNORECASE,
)
_CMD_FILTER_B64_RE = re.compile(r"kv_cache_hud\.cmd_filter\b.*?--cmd-b64\s+['\"]?([A-Za-z0-9+/=]+)['\"]?", re.IGNORECASE)
_ZERO_EXIT_RE = re.compile(r"Command exited with code\s+0\b", re.IGNORECASE)
_NONZERO_EXIT_RE = re.compile(r"Command exited with code\s+(-?[1-9]\d*)", re.IGNORECASE)
_FAILURE_OUTPUT_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|FAILED\s*\((?:failures|errors)=|\bERROR:\s+test_|"
    r"Command failed|SyntaxError:|ImportError:|ModuleNotFoundError:|AssertionError:|"
    r"npm ERR!|error\[E\d{4}\]:|error TS\d{4}:)",
    re.IGNORECASE,
)


def _is_verify_command(cmd_txt: str) -> bool:
    raw = (cmd_txt or "").strip()
    if not raw:
        return False
    m_wrap = _CMD_FILTER_B64_RE.search(raw)
    if m_wrap:
        try:
            raw = base64.b64decode(m_wrap.group(1).encode("ascii")).decode("utf-8", errors="replace")
        except Exception:
            return False
    for segment in re.split(r"(?:;|&&|\|\||\r?\n)", raw):
        if _VERIFY_SEG_RE.search(segment):
            return True
    return False


def _extract_tool_failure(tool_name: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
    err_str = str(payload.get("error") or "").strip()
    if err_str:
        return True, err_str
    if bool(payload.get("isError", False)):
        return True, "Tool returned isError=true"

    confirmed_zero_exit = False
    for key in ("exitCode", "exit_code", "returnCode", "return_code"):
        val = payload.get(key)
        if val is not None and not isinstance(val, bool):
            code = _safe_int(val, 0)
            if code != 0:
                return True, f"Exit code {code}"
            confirmed_zero_exit = True

    resp = payload.get("toolResponse")
    if resp is None:
        resp = payload.get("result")
    if resp is None:
        resp = payload.get("response")

    text_chunks = []
    if isinstance(resp, dict):
        if bool(resp.get("isError", False)) or str(resp.get("status") or "").lower() in ("error", "failed"):
            msg = str(resp.get("error") or resp.get("message") or "Tool failed").strip()
            return True, msg[:160]
        if str(resp.get("error") or "").strip():
            return True, str(resp.get("error")).strip()[:160]
        for key in ("exitCode", "exit_code", "returnCode", "return_code"):
            val = resp.get(key)
            if val is not None and not isinstance(val, bool):
                code = _safe_int(val, 0)
                if code != 0:
                    return True, f"Exit code {code}"
                confirmed_zero_exit = True
        for key in ("output", "stdout", "stderr", "text", "content"):
            val = resp.get(key)
            if isinstance(val, str) and val:
                text_chunks.append(val)
            elif isinstance(val, list):
                for item in val[:4]:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        text_chunks.append(item["text"])
    elif isinstance(resp, str) and resp:
        text_chunks.append(resp)

    if text_chunks and (tool_name or "").lower() == "run_command":
        joined = "\n".join(text_chunks)[-4000:]
        m_code = _NONZERO_EXIT_RE.search(joined)
        if m_code:
            return True, f"Command exited with code {m_code.group(1)}"
        if confirmed_zero_exit or _ZERO_EXIT_RE.search(joined):
            return False, ""
        m_fail = _FAILURE_OUTPUT_RE.search(joined)
        if m_fail:
            return True, m_fail.group(0)[:120]

    return False, ""


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(val))
        except (TypeError, ValueError, OverflowError):
            return default


def _is_goal_mode(payload: Dict[str, Any]) -> bool:
    if payload.get("goalMode") or payload.get("isGoalMode"):
        return True
    prompt_text = str(payload.get("lastUserInput") or "")
    return bool(prompt_text and _GOAL_MODE_RE.search(prompt_text))


def _read_worker_topology(
    resolved_dir: Path,
    conv_id: str,
    live_snap: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not conv_id:
        return None
    if isinstance(live_snap, dict):
        sessions = live_snap.get("sessions")
        if isinstance(sessions, dict) and isinstance(sessions.get(conv_id), dict):
            return sessions[conv_id]
    # Immutable topology (parent_session_id, nesting_depth, agent_name) stays valid even when live metrics are stale.
    stale_snap = read_hud_snapshot(resolved_dir, max_age_s=0.0)
    if not isinstance(stale_snap, dict):
        return None
    sessions = stale_snap.get("sessions")
    if not isinstance(sessions, dict):
        return None
    raw = sessions.get(conv_id)
    if not isinstance(raw, dict):
        return None
    return {
        "parent_session_id": str(raw.get("parent_session_id") or ""),
        "nesting_depth": _safe_int(raw.get("nesting_depth"), 0),
        "agent_name": str(raw.get("agent_name") or ""),
    }


def _inspect_transcript_tail(transcript_path: str) -> Dict[str, Any]:
    empty = {
        "available": False,
        "last_type": "",
        "effective_last_type": "",
        "last_step_index": 0,
        "last_user_step_index": 0,
        "tail_truncated": False,
        "trailing_wakeup": False,
    }
    raw_path = str(transcript_path or "").strip()
    if not raw_path:
        return empty
    path = Path(raw_path)
    try:
        if not path.is_file():
            return empty
        size = path.stat().st_size
    except OSError:
        return empty
    if size <= 0:
        return empty

    def _read_tail_objs(max_bytes: int) -> tuple[list[Dict[str, Any]], bool]:
        seek_pos = max(0, size - max_bytes)
        try:
            with path.open("rb") as fh:
                if seek_pos > 0:
                    fh.seek(seek_pos)
                chunk = fh.read()
        except OSError:
            return [], False
        lines = [ln.strip() for ln in chunk.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            return [], False
        # Verify the final non-empty line parses cleanly so we never mistake an older line for the tail.
        try:
            last_parsed = json.loads(lines[-1])
            if not isinstance(last_parsed, dict):
                return [], False
        except json.JSONDecodeError:
            return [], True

        objs: list[Dict[str, Any]] = []
        for line in lines:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objs.append(obj)
        return objs, False

    objs, truncated_last = _read_tail_objs(_TAIL_INITIAL_BYTES)
    if truncated_last and size > _TAIL_INITIAL_BYTES:
        objs, truncated_last = _read_tail_objs(_TAIL_MEDIUM_BYTES)
    if truncated_last and size > _TAIL_MEDIUM_BYTES:
        objs, truncated_last = _read_tail_objs(_TAIL_MAX_BYTES)

    if truncated_last and not objs:
        return {
            "available": True,
            "last_type": "TRUNCATED_HUGE_LINE",
            "effective_last_type": "TRUNCATED_HUGE_LINE",
            "last_step_index": 0,
            "last_user_step_index": 0,
            "tail_truncated": True,
            "trailing_wakeup": False,
        }
    if not objs:
        return empty

    last_obj = objs[-1]
    last_type = str(last_obj.get("type") or "").strip().upper()
    last_step_index = _safe_int(last_obj.get("step_index"), 0)

    # Walk backward past benign trailing SYSTEM_MESSAGEs (e.g. SessionStart skeleton / UI note),
    # while immediately flagging reactive wakeup / continuation SYSTEM_MESSAGEs.
    effective_last_type = last_type
    trailing_wakeup = False
    if last_type == "SYSTEM_MESSAGE":
        for obj in reversed(objs):
            otype = str(obj.get("type") or "").strip().upper()
            if otype == "SYSTEM_MESSAGE":
                content = str(obj.get("content") or "")
                if _WAKEUP_SYSTEM_RE.search(content):
                    trailing_wakeup = True
                    break
                continue
            effective_last_type = otype
            break

    last_user_step_index = 0
    for obj in reversed(objs):
        if str(obj.get("type") or "").strip().upper() == "USER_INPUT":
            last_user_step_index = _safe_int(obj.get("step_index"), 0)
            break

    return {
        "available": bool(last_type),
        "last_type": last_type,
        "effective_last_type": effective_last_type,
        "last_step_index": last_step_index,
        "last_user_step_index": last_user_step_index,
        "tail_truncated": False,
        "trailing_wakeup": trailing_wakeup,
    }


def _is_fresh_user_turn(
    payload: Dict[str, Any],
    tail_info: Dict[str, Any],
    is_new_prompt: bool = True,
) -> bool:
    if bool(payload.get("continuationActive", False)):
        return False
    if _safe_int(payload.get("invocationNum"), 0) > 1:
        return False
    if tail_info.get("trailing_wakeup"):
        return False
    if tail_info.get("tail_truncated"):
        return bool(is_new_prompt)
    eff_type = str(tail_info.get("effective_last_type") or tail_info.get("last_type") or "").upper()
    if tail_info.get("available") and eff_type:
        if eff_type == "USER_INPUT":
            return True
        if eff_type == "PLANNER_RESPONSE":
            # Handles unflushed USER_INPUT lag on idle sessions while rejecting repeated-prompt wakeups.
            return bool(is_new_prompt)
        return False
    return True


def _detect_execution_context(payload: Dict[str, Any], sinfo: Optional[Dict[str, Any]]) -> Dict[str, bool]:
    prompt_text = str(payload.get("lastUserInput") or "")
    is_goal_mode = _is_goal_mode(payload)
    is_swarm_prompt = bool(prompt_text and _SWARM_PROMPT_RE.search(prompt_text))

    payload_depth = _safe_int(payload.get("nestingDepth"), 0)
    snap_depth = _safe_int(sinfo.get("nesting_depth"), 0) if isinstance(sinfo, dict) else 0
    snap_parent = str(sinfo.get("parent_session_id") or "") if isinstance(sinfo, dict) else ""

    is_worker = bool(
        snap_depth > 0
        or bool(snap_parent)
        or payload_depth > 0
        or bool(payload.get("parentConversationId"))
        or bool(payload.get("isSubagent"))
        or bool(str(payload.get("agentName") or "").strip())
    )

    is_active_swarm_coordinator = False
    if isinstance(sinfo, dict):
        has_swarm_tools = bool(sinfo.get("has_swarm_tools", False))
        active_children = _safe_int(sinfo.get("active_children_count"), 0)
        total_children = _safe_int(sinfo.get("total_children_count"), 0)
        not_fully_idle = bool(sinfo.get("not_fully_idle", False))
        is_running = bool(sinfo.get("is_running", False))
        is_active_swarm_coordinator = bool(
            active_children > 0
            or ((has_swarm_tools or total_children > 0) and (not_fully_idle or is_running))
        )

    return {
        "is_goal_mode": is_goal_mode,
        "is_swarm_prompt": is_swarm_prompt,
        "is_worker": is_worker,
        "is_active_swarm_coordinator": is_active_swarm_coordinator,
    }


def _fmt_tok(val: int) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}k"
    return str(int(val))


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


def _extract_workspace_path(payload: Dict[str, Any]) -> str:
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths:
        first = str(ws_paths[0] or "").strip()
        if first:
            return first.replace("\\", "/").rstrip("/")
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        norm = cwd.replace("\\", "/").rstrip("/")
        if not norm.lower().endswith("/.gemini/config/plugins/kv-cache-hud"):
            return norm
    return ""


def _format_findings_markdown(res: Dict[str, Any], blocked: bool) -> str:
    findings = res.get("findings") or []
    header = (
        "🛑 **KenShield Defender — ĐÃ CHẶN TRƯỚC KHI GỬI LÊN SERVER**"
        if blocked
        else "⚠️ **KenShield Defender — Cảnh báo tiền gửi**"
    )
    lines = [header]
    for item in findings[:4]:
        lines.append(f"- `{item.get('rule_id')}`: {item.get('label')} — *{item.get('suggestion', '')}*")
    if res.get("redacted_count", 0) > 0:
        lines.append("- Gợi ý: Mở **KenShield Defender** (Side Pane) để che bí mật 1-click rồi gửi lại.")
    return "\n".join(lines)


def _load_preflight(data_dir: Optional[Path] = None) -> "PreflightFilter":
    from .preflight_filter import PreflightFilter

    base = resolve_data_dir(data_dir)
    return PreflightFilter(
        config_path=base / "filter_rules.json",
        log_path=base / "filter_events.jsonl",
    )


def _check_pre_swarm_hygiene_gate(
    pf: PreflightFilter,
    snap: Optional[Dict[str, Any]],
    conv_id: str,
    prompt_text: str,
    resolved_dir: Path,
    tail_info: Dict[str, Any],
    exec_ctx: Dict[str, bool],
    is_fresh_turn: bool,
) -> Optional[Dict[str, Any]]:
    cfg = pf.config
    if (
        not cfg.pre_swarm_hygiene_enabled
        or cfg.mode == "audit"
        or not conv_id
        or not isinstance(snap, dict)
        or not is_fresh_turn
        or not exec_ctx.get("is_swarm_prompt", False)
        or exec_ctx.get("is_active_swarm_coordinator", False)
        or exec_ctx.get("is_worker", False)
    ):
        return None
    if _COLD_BYPASS_RE.match(prompt_text or ""):
        return None

    sessions = snap.get("sessions")
    if not isinstance(sessions, dict):
        return None
    sinfo = sessions.get(conv_id)
    if not isinstance(sinfo, dict):
        return None

    ctx = _safe_int(sinfo.get("current_context"), 0)
    if ctx < cfg.pre_swarm_hygiene_tokens:
        return None

    last_touch = float(sinfo.get("last_touch_ts", 0.0) or 0.0)
    user_step_idx = _safe_int(tail_info.get("last_user_step_index"), 0)
    p_hash = compute_prompt_hash(prompt_text)

    if not check_cold_cache_circuit_breaker(
        resolved_dir, conv_id, last_touch, user_step_idx, p_hash, shard_kind="pre_swarm"
    ):
        return None

    record_cold_cache_block(
        resolved_dir,
        conv_id=conv_id,
        touch_ts=last_touch,
        user_step_idx=user_step_idx,
        prompt_hash=p_hash,
        kind="pre_swarm_hygiene",
        shard_kind="pre_swarm",
    )
    pf._append_event(
        {
            "ts": time.time(),
            "source": "pre_swarm_hygiene",
            "model_name": str(sinfo.get("model") or ""),
            "decision": "BLOCK",
            "rule_ids": ["PRE_SWARM_HYGIENE"],
            "labels": [f"Nhắc cắt phiên trước khi mở /swarm trên ngữ cảnh nặng ({_fmt_tok(ctx)} tok)"],
            "snippet": (prompt_text or "")[:80],
        }
    )
    append_hook_event(
        resolved_dir,
        {
            "kind": "pre_swarm_hygiene",
            "conversation_id": conv_id,
            "context_tokens": ctx,
            "ts": time.time(),
        },
    )
    msg = (
        f"🐝 **KenShield Defender Pre-Swarm Hygiene Gate — KHỞI CHẠY SWARM TRÊN PHIÊN NẶNG ({_fmt_tok(ctx)} tok)**\n"
        f"- Phiên hiện tại đang giữ **~{_fmt_tok(ctx)} tokens**. Khi chạy `/swarm` hoặc `/teamwork`, các worker chạy lâu (>5 phút TTL) sẽ làm phiên điều phối bị rớt cache liên tục và đốt lại **~{_fmt_tok(ctx)} Fresh Input** mỗi lần thức dậy.\n"
        f"- **Khuyến nghị (tiết kiệm mạnh):** Mở **KenShield Defender** (Side Pane) → bấm **Sang phiên mới** (1-click Smart Handoff chỉ ~1.5k tok) rồi chạy `/swarm` trên phiên sạch.\n"
        f"- **Vẫn muốn chạy tiếp trên phiên này:** Gửi lại câu lệnh với tiền tố `!go ` ở đầu."
    )
    return {
        "injectSteps": [{"errorMessage": {"userMessage": msg}}],
        "terminationBehavior": "terminate",
    }


def _check_cold_cache_guard(
    pf: PreflightFilter,
    snap: Optional[Dict[str, Any]],
    conv_id: str,
    prompt_text: str,
    resolved_dir: Path,
    tail_info: Dict[str, Any],
    exec_ctx: Dict[str, bool],
    is_fresh_turn: bool,
) -> Optional[Dict[str, Any]]:
    cfg = pf.config
    if not cfg.cold_cache_guard_enabled or cfg.mode == "audit" or not conv_id or not isinstance(snap, dict):
        return None
    if _COLD_BYPASS_RE.match(prompt_text or ""):
        return None
    sessions = snap.get("sessions")
    if not isinstance(sessions, dict):
        return None
    sinfo = sessions.get(conv_id)
    if not isinstance(sinfo, dict):
        return None

    ctx = _safe_int(sinfo.get("current_context"), 0)
    last_touch = float(sinfo.get("last_touch_ts", 0.0) or 0.0)
    ttl_window = float(snap.get("ttl_seconds", 300.0) or 300.0)
    if ctx < cfg.cold_cache_min_tokens or last_touch <= 0.0:
        return None

    live_ttl = max(0.0, ttl_window - max(0.0, time.time() - last_touch))
    if live_ttl > 0.0:
        return None

    user_step_idx = _safe_int(tail_info.get("last_user_step_index"), 0)
    p_hash = compute_prompt_hash(prompt_text)

    is_autonomous = bool(
        not is_fresh_turn
        or exec_ctx.get("is_worker", False)
        or exec_ctx.get("is_active_swarm_coordinator", False)
        or exec_ctx.get("is_goal_mode", False)
    )
    if is_autonomous:
        if cfg.cold_cache_autonomous_policy == "bypass":
            return None
        if mark_cold_cache_warned(resolved_dir, conv_id, last_touch, user_step_idx):
            role_tag = (
                "Swarm Coordinator"
                if exec_ctx.get("is_active_swarm_coordinator")
                else "Worker"
                if exec_ctx.get("is_worker")
                else "Goal Mode"
                if exec_ctx.get("is_goal_mode")
                else "Mid-Turn / Wakeup"
            )
            pf._append_event(
                {
                    "ts": time.time(),
                    "source": "cold_cache_guard",
                    "model_name": str(sinfo.get("model") or ""),
                    "decision": "WARN",
                    "rule_ids": ["COLD_CACHE_AUTONOMOUS_WARN"],
                    "labels": [f"Cache hết TTL ({_fmt_tok(ctx)} tok) trên luồng tự trị [{role_tag}] — cho qua không chặn"],
                    "snippet": (prompt_text or "")[:80],
                }
            )
            warn_md = (
                f"🧊 **KenShield Cold-Cache Notice ({role_tag})** · Phiên đang giữ **{_fmt_tok(ctx)} tok** với TTL `00:00` "
                "(đã tự động cho qua để không làm gián đoạn luồng suy luận / Swarm)."
            )
            return {"terminationBehavior": "", "warn_markdown": warn_md}
        return None

    if not try_trip_cold_cache_circuit_breaker(
        resolved_dir,
        conv_id=conv_id,
        touch_ts=last_touch,
        user_step_idx=user_step_idx,
        prompt_hash=p_hash,
        kind="cold_cache",
    ):
        if mark_cold_cache_warned(resolved_dir, conv_id, last_touch, user_step_idx):
            pf._append_event(
                {
                    "ts": time.time(),
                    "source": "cold_cache_guard",
                    "model_name": str(sinfo.get("model") or ""),
                    "decision": "WARN",
                    "rule_ids": ["COLD_CACHE_BREAKER_DEGRADE"],
                    "labels": [f"Circuit breaker hạ cấp xuống WARN ({_fmt_tok(ctx)} tok) để chống lặp chặn"],
                    "snippet": (prompt_text or "")[:80],
                }
            )
            warn_md = (
                f"⚠️ **KenShield Cold-Cache Circuit Breaker** · Phiên **{_fmt_tok(ctx)} tok** đã hết TTL (`00:00`). "
                "Đã tự động hạ cấp sang cảnh báo để tránh vòng lặp chặn — cân nhắc dùng **Sang phiên mới** sau lượt này."
            )
            return {"terminationBehavior": "", "warn_markdown": warn_md}
        return None
    pf._append_event(
        {
            "ts": time.time(),
            "source": "cold_cache_guard",
            "model_name": str(sinfo.get("model") or ""),
            "decision": "BLOCK",
            "rule_ids": ["COLD_CACHE_GUARD"],
            "labels": [f"Chặn gửi lên phiên hết TTL ({_fmt_tok(ctx)} tok) để tránh tạo Cây vàng"],
            "snippet": (prompt_text or "")[:80],
        }
    )
    append_hook_event(
        resolved_dir,
        {
            "kind": "cold_cache_guard",
            "conversation_id": conv_id,
            "context_tokens": ctx,
            "ts": time.time(),
        },
    )
    msg = (
        f"🧊 **KenShield Defender Cold-Cache Guard — ĐÃ PHANH TRƯỚC KHI TẠO CÂY VÀNG**\n"
        f"- Phiên này đang giữ **{_fmt_tok(ctx)} tokens** nhưng **TTL 5 phút đã hết (`00:00`)**.\n"
        f"- Gửi tiếp câu này sẽ lập tức đốt lại toàn bộ **~{_fmt_tok(ctx)} Fresh Input**.\n"
        f"- **Cách tiết kiệm:** Mở **KenShield Defender** (Side Pane) → bấm **Sang phiên mới** (1-click Smart Handoff chỉ tốn ~1.5k tok).\n"
        f"- **Vẫn muốn gửi tiếp phiên cũ:** Gửi lại câu lệnh với tiền tố `!go ` ở đầu."
    )
    return {
        "injectSteps": [{"errorMessage": {"userMessage": msg}}],
        "terminationBehavior": "terminate",
    }


def process_antigravity_pre_invocation(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    prompt_text = str(payload.get("lastUserInput") or "")
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    workspace_paths = payload.get("workspacePaths") or []

    resolved_dir = resolve_data_dir(data_dir)
    snap = read_hud_snapshot(resolved_dir, max_age_s=20.0)
    pf = _load_preflight(resolved_dir)

    if conv_id:
        ws_path = _extract_workspace_path(payload)
        if ws_path:
            append_hook_event(
                resolved_dir,
                {
                    "kind": "session_touch",
                    "conversation_id": conv_id,
                    "workspace_path": ws_path,
                    "ts": time.time(),
                },
            )

    if not pf.config.master_enabled:
        return {}

    tail_info = _inspect_transcript_tail(str(payload.get("transcriptPath") or ""))
    sessions_map = snap.get("sessions") if isinstance(snap, dict) else None
    sinfo = sessions_map.get(conv_id) if (conv_id and isinstance(sessions_map, dict)) else None
    if conv_id:
        if _REREAD_RE.search(prompt_text):
            invalidate_all_cached_reads(resolved_dir, conv_id)
        elif isinstance(sinfo, dict) and _safe_int(sinfo.get("last_step_delta"), 0) < -25_000:
            invalidate_all_cached_reads(
                resolved_dir,
                conv_id,
                compaction_step_idx=_safe_int(sinfo.get("last_step_index"), 0),
            )
    topo_info = sinfo if isinstance(sinfo, dict) else _read_worker_topology(resolved_dir, conv_id, live_snap=snap)
    exec_ctx = _detect_execution_context(payload, topo_info)

    user_step_idx = _safe_int(tail_info.get("last_user_step_index"), 0)
    p_hash = compute_prompt_hash(prompt_text)
    prev_eval = get_pre_invocation_eval_state(resolved_dir, conv_id) if conv_id else {"eval_prompt_hash": "", "eval_turn_closed": False}
    is_new_prompt = bool(
        prev_eval.get("eval_turn_closed", False)
        or (p_hash and p_hash != prev_eval["eval_prompt_hash"])
    )
    is_fresh_turn = _is_fresh_user_turn(payload, tail_info, is_new_prompt=is_new_prompt)
    first_eval = mark_pre_invocation_evaluated(resolved_dir, conv_id, p_hash, user_step_idx) if conv_id else True
    should_record_eval = is_fresh_turn and first_eval

    res = pf.evaluate(
        prompt_text,
        model_name=model_name,
        source="antigravity_hook",
        record_event=should_record_eval,
    )
    if snap is not None and res.get("decision") != "BLOCK" and should_record_eval:
        res["tier_hint"] = str(snap.get("tier_inline_hint") or "")

    decision = str(res.get("decision") or "PASS")
    if decision == "BLOCK":
        if conv_id:
            record_dlp_block(resolved_dir, conv_id=conv_id)
        if not should_record_eval and res.get("findings"):
            snippet = str(res.get("masked_text") or prompt_text)[:120]
            pf._append_event(
                {
                    "ts": time.time(),
                    "source": "antigravity_hook",
                    "model_name": model_name,
                    "decision": "BLOCK",
                    "rule_ids": [f["rule_id"] for f in res["findings"]],
                    "labels": [f["label"] for f in res["findings"][:4]],
                    "snippet": snippet,
                }
            )
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": _format_findings_markdown(res, blocked=True),
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    swarm_gate = _check_pre_swarm_hygiene_gate(
        pf, snap, conv_id, prompt_text, resolved_dir, tail_info, exec_ctx, is_fresh_turn
    )
    if swarm_gate is not None:
        return swarm_gate

    cold_warn_md = ""
    cold_res = _check_cold_cache_guard(
        pf, snap, conv_id, prompt_text, resolved_dir, tail_info, exec_ctx, is_fresh_turn
    )
    if cold_res is not None:
        if cold_res.get("terminationBehavior") == "terminate":
            return cold_res
        cold_warn_md = str(cold_res.get("warn_markdown") or "")

    is_autonomous_budget = bool(
        exec_ctx.get("is_goal_mode", False)
        or exec_ctx.get("is_swarm_prompt", False)
        or exec_ctx.get("is_worker", False)
        or exec_ctx.get("is_active_swarm_coordinator", False)
    )
    if conv_id and pf.config.task_spend_cap_enabled:
        cur_total_fresh = _safe_int(sinfo.get("total_fresh_input"), 0) if isinstance(sinfo, dict) else 0
        reset_task_budget_if_new_turn(
            resolved_dir,
            conv_id=conv_id,
            prompt_text=prompt_text,
            session_total_fresh=cur_total_fresh,
            goal_mode=is_autonomous_budget,
        )

    notes = []
    if decision == "WARN" and should_record_eval:
        notes.append(_format_findings_markdown(res, blocked=False))
    if cold_warn_md:
        notes.append(cold_warn_md)
    tier_hint = str(res.get("tier_hint") or "").strip() if should_record_eval else ""
    if tier_hint:
        notes.append(tier_hint)

    if notes:
        # Leave systemMessage empty so the model never reads this UI note and KV Cache prefix stays intact.
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": "\n\n".join(notes)},
                    }
                }
            ],
            "terminationBehavior": "",
        }
    return {}


def process_antigravity_pre_tool(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_id = str(tool_call.get("id") or "")
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    cwd = str(payload.get("cwd") or "")

    resolved_dir = resolve_data_dir(data_dir)
    pf = _load_preflight(resolved_dir)

    if not pf.config.master_enabled:
        if conv_id:
            append_hook_event(
                resolved_dir,
                {
                    "kind": "tool_start",
                    "conversation_id": conv_id,
                    "workspace_path": _extract_workspace_path(payload),
                    "tool_id": tool_id,
                    "tool_name": tool_name,
                    "step_idx": payload.get("stepIdx"),
                    "ts": time.time(),
                },
            )
        return {"decision": "allow"}

    res = pf.evaluate_tool_call(tool_name, args, model_name=model_name)
    decision = str(res.get("decision") or "PASS")
    findings = res.get("findings") or []
    if pf.config.mode != "audit":
        if decision == "BLOCK":
            reason = "; ".join(f"{f.get('rule_id')}: {f.get('label')}" for f in findings[:3])
            return {"decision": "deny", "reason": f"[KenShield Defender] Đã chặn công cụ: {reason}"}
        if decision == "WARN":
            reason = "; ".join(f"{f.get('rule_id')}: {f.get('label')}" for f in findings[:3])
            return {"decision": "ask", "reason": f"[KenShield Defender] Kiểm tra rủi ro secret/chính sách: {reason}"}

    snap = read_hud_snapshot(resolved_dir, max_age_s=30.0) if (conv_id and (pf.config.doom_loop_enabled or pf.config.task_spend_cap_enabled or pf.config.dup_read_guard_enabled)) else None
    sessions_map = snap.get("sessions") if isinstance(snap, dict) else None
    sinfo = sessions_map.get(conv_id) if (conv_id and isinstance(sessions_map, dict)) else None
    topo_info = sinfo if isinstance(sinfo, dict) else _read_worker_topology(resolved_dir, conv_id, live_snap=snap)
    exec_ctx = _detect_execution_context(payload, topo_info)
    is_worker = exec_ctx["is_worker"]
    is_autonomous_budget = bool(
        exec_ctx["is_goal_mode"]
        or exec_ctx["is_swarm_prompt"]
        or is_worker
        or exec_ctx["is_active_swarm_coordinator"]
    )

    if pf.config.doom_loop_enabled and conv_id:
        sig = normalize_tool_signature(tool_name, args)
        streak = check_doom_loop_streak(
            resolved_dir,
            conv_id=conv_id,
            signature=sig,
            threshold=pf.config.doom_loop_threshold,
        )
        if streak > 0:
            pf._append_event(
                {
                    "ts": time.time(),
                    "source": "doom_loop_breaker",
                    "model_name": model_name,
                    "decision": "WARN",
                    "rule_ids": ["DOOM_LOOP_BREAK"],
                    "labels": [f"Phanh vòng lặp lỗi {streak} lần liên tiếp trên {sig[:64]}"],
                    "snippet": sig[:120],
                }
            )
            append_hook_event(
                resolved_dir,
                {
                    "kind": "doom_loop_break",
                    "conversation_id": conv_id,
                    "tool_name": tool_name,
                    "signature": sig[:80],
                    "streak": streak,
                    "is_worker": is_worker,
                    "ts": time.time(),
                },
            )
            if pf.config.mode != "audit":
                if is_worker:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[KenShield Defender Doom-Loop Breaker (Worker)] `{tool_name}` đã lỗi liên tiếp {streak} lần trên cùng mục tiêu "
                            f"({sig[:72]}). Dừng lặp lại thao tác này — hãy đổi chiến lược xử lý hoặc báo cáo blocker lên Coordinator."
                        ),
                    }
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"[KenShield Defender Doom-Loop Breaker] `{tool_name}` đã lỗi liên tiếp {streak} lần trên cùng mục tiêu "
                        f"({sig[:72]}). Dừng đoán mò — hãy dùng `systematic-debugging-lite` / `graph_impact` để truy gốc lỗi "
                        "hoặc xác nhận đổi hướng?"
                    ),
                }

    # Check Duplicate-Read Guard BEFORE incrementing Task Spend Cap so denied duplicate reads do not burn budget.
    low_tool = tool_name.lower()
    if pf.config.dup_read_guard_enabled and conv_id and low_tool in _READ_TOOLS:
        if isinstance(sinfo, dict) and _safe_int(sinfo.get("last_step_delta"), 0) < -25_000:
            invalidate_all_cached_reads(
                resolved_dir,
                conv_id,
                compaction_step_idx=_safe_int(sinfo.get("last_step_index"), 0),
            )
        resolved_read = resolve_read_target(args, cwd=cwd)
        if resolved_read is not None:
            target_path, start_line, end_line = resolved_read
            dup = check_duplicate_read(
                resolved_dir,
                conv_id=conv_id,
                target_path=target_path,
                start_line=start_line,
                end_line=end_line,
                window_s=float(pf.config.dup_read_window_s),
            )
            if dup is not None:
                est_tok = int(dup["est_tokens"])
                prev_step = int(dup["prev_step"])
                range_txt = f"dòng {start_line}-{end_line}" if end_line < 999_999_999 else "toàn tệp"
                pf._append_event(
                    {
                        "ts": time.time(),
                        "source": "dup_read_guard",
                        "model_name": model_name,
                        "decision": "BLOCK" if pf.config.mode != "audit" else "WARN",
                        "rule_ids": ["DUP_READ_BLOCK"],
                        "labels": [
                            f"Chặn đọc lặp {target_path.name} ({range_txt}, ~{_fmt_tok(est_tok)} tok) — chưa đổi từ bước #{prev_step}"
                        ],
                        "snippet": str(target_path)[:120],
                    }
                )
                append_hook_event(
                    resolved_dir,
                    {
                        "kind": "dup_read_block",
                        "conversation_id": conv_id,
                        "tool_name": tool_name,
                        "file": str(target_path),
                        "est_tokens": est_tok,
                        "prev_step": prev_step,
                        "ts": time.time(),
                    },
                )
                if pf.config.mode != "audit":
                    return {
                        "decision": "deny",
                        "reason": (
                            f"[KenShield Duplicate-Read Guard] Tệp `{target_path.name}` ({range_txt}) chưa thay đổi trên đĩa "
                            f"kể từ bước #{prev_step}. Dùng lại nội dung đã đọc trong ngữ cảnh thay vì đọc lặp."
                        ),
                    }

    if pf.config.task_spend_cap_enabled and conv_id:
        cur_total_fresh = _safe_int(sinfo.get("total_fresh_input"), 0) if isinstance(sinfo, dict) else 0
        cap_hit = check_and_increment_task_budget(
            resolved_dir,
            conv_id=conv_id,
            max_tool_calls=pf.config.task_max_tool_calls,
            max_fresh_tokens=pf.config.task_max_fresh_tokens,
            current_total_fresh=cur_total_fresh,
            goal_mode=is_autonomous_budget,
        )
        if cap_hit is not None:
            if cap_hit["reason_kind"] == "FRESH_TOKENS":
                cap_label = (
                    f"Đốt Fresh Input lượt này chạm {_fmt_tok(cap_hit['turn_fresh'])} "
                    f"(trần {_fmt_tok(cap_hit['limit'])}) sau {cap_hit['tool_calls']} tool calls"
                )
            else:
                cap_label = (
                    f"Vượt trần {cap_hit['limit']} tool calls trong cùng 1 lượt "
                    f"(hiện tại: {cap_hit['tool_calls']} bước)"
                )
            pf._append_event(
                {
                    "ts": time.time(),
                    "source": "spend_cap",
                    "model_name": model_name,
                    "decision": "WARN",
                    "rule_ids": ["TASK_SPEND_CAP"],
                    "labels": [cap_label],
                    "snippet": f"{tool_name} ({conv_id[:12]})",
                }
            )
            append_hook_event(
                resolved_dir,
                {
                    "kind": "spend_cap_hit",
                    "conversation_id": conv_id,
                    "tool_name": tool_name,
                    "reason_kind": cap_hit["reason_kind"],
                    "tool_calls": cap_hit["tool_calls"],
                    "turn_fresh": cap_hit["turn_fresh"],
                    "limit": cap_hit["limit"],
                    "ts": time.time(),
                },
            )
            if pf.config.mode != "audit":
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"[KenShield Task Spend Cap] {cap_label}. "
                        "Xác nhận cho AI chạy tiếp hay dừng lại cắt phiên / đổi hướng?"
                    ),
                }

    if conv_id:
        append_hook_event(
            resolved_dir,
            {
                "kind": "tool_start",
                "conversation_id": conv_id,
                "workspace_path": _extract_workspace_path(payload),
                "tool_id": tool_id,
                "tool_name": tool_name,
                "step_idx": payload.get("stepIdx"),
                "ts": time.time(),
            },
        )

    bloat = pf.evaluate_bloat_shield(tool_name, args, cwd=cwd, data_dir=resolved_dir, conv_id=conv_id)
    if bloat is not None:
        if conv_id and bloat.get("rule_id") == "BLOAT_READ_CAP":
            ov = bloat.get("overwrite") if isinstance(bloat.get("overwrite"), dict) else {}
            cap_end = _safe_int(ov.get("EndLine", ov.get("end_line")), pf.config.bloat_read_max_lines)
            record_pending_read_cap(
                resolved_dir,
                conv_id=conv_id,
                target_path=Path(str(bloat.get("file") or "")),
                max_end_line=cap_end,
                tool_id=tool_id,
            )
        append_hook_event(
            resolved_dir,
            {
                "kind": "bloat_shield",
                "conversation_id": conv_id,
                "tool_name": tool_name,
                "rule_id": bloat["rule_id"],
                "file": bloat["file"],
                "size_kb": bloat["size_kb"],
                "est_tokens": bloat["est_tokens"],
                "ts": time.time(),
            },
        )
        return {
            "decision": "allow",
            "reason": bloat["reason"],
            "overwrite": bloat["overwrite"],
        }

    return {"decision": "allow"}


def process_antigravity_post_tool(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_id = str(tool_call.get("id") or "")
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    conv_id = str(payload.get("conversationId") or "")
    cwd = str(payload.get("cwd") or "")
    failed, err_str = _extract_tool_failure(tool_name, payload)
    step_idx = _safe_int(payload.get("stepIdx"), 0)
    if conv_id:
        resolved_dir = resolve_data_dir(data_dir)
        pf = _load_preflight(resolved_dir)
        if pf.config.master_enabled:
            sig = normalize_tool_signature(tool_name, args)
            record_doom_loop_outcome(resolved_dir, conv_id=conv_id, signature=sig, failed=failed)

            low_tool = tool_name.lower()
            if low_tool in _READ_TOOLS and not failed:
                resolved_read = resolve_read_target(args, cwd=cwd)
                if resolved_read is not None:
                    target_path, start_line, end_line = resolved_read
                    record_successful_read(
                        resolved_dir,
                        conv_id=conv_id,
                        target_path=target_path,
                        start_line=start_line,
                        end_line=end_line,
                        step_idx=step_idx,
                        tool_id=tool_id,
                    )
            elif low_tool in _WRITE_TOOLS:
                for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
                    raw_p = str(args.get(key) or "").strip()
                    if raw_p:
                        p = Path(raw_p)
                        if not p.is_absolute() and cwd:
                            p = Path(cwd) / p
                        invalidate_cached_read(resolved_dir, conv_id=conv_id, target_path=p)
                        if not failed:
                            record_code_edit(resolved_dir, conv_id=conv_id, target_path=p)
                        break
            elif low_tool == "run_command" and not failed:
                cmd_txt = str(args.get("CommandLine") or args.get("command") or "")
                if cmd_txt and _is_verify_command(cmd_txt):
                    record_verify_pass(resolved_dir, conv_id=conv_id)

        append_hook_event(
            resolved_dir,
            {
                "kind": "tool_end",
                "conversation_id": conv_id,
                "tool_id": tool_id,
                "tool_name": tool_name,
                "step_idx": step_idx,
                "error": err_str,
                "ts": time.time(),
            },
        )
    return {}


def process_antigravity_post_invocation(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    conv_id = str(payload.get("conversationId") or "")
    if not conv_id:
        return {}
    resolved_dir = resolve_data_dir(data_dir)
    pf = _load_preflight(resolved_dir)
    if not pf.config.master_enabled or not pf.config.post_turn_summary_enabled:
        return {}

    snap = read_hud_snapshot(resolved_dir, max_age_s=20.0)
    if not isinstance(snap, dict):
        return {}
    sessions = snap.get("sessions")
    if not isinstance(sessions, dict):
        return {}
    sinfo = sessions.get(conv_id)
    if not isinstance(sinfo, dict):
        return {}

    step_idx = _safe_int(sinfo.get("last_step_index"), 0)
    ctx = _safe_int(sinfo.get("current_context"), 0)
    cache_pct = float(sinfo.get("cache_pct", 0.0) or 0.0)
    last_fresh = _safe_int(sinfo.get("last_step_fresh"), 0)
    last_delta = _safe_int(sinfo.get("last_step_delta"), 0)
    last_miss = bool(sinfo.get("last_step_miss", False))
    last_bloat = bool(sinfo.get("last_step_bloat", False))
    miss_reason = str(sinfo.get("last_miss_reason") or "")
    ttl_rem = float(sinfo.get("ttl_remaining_s", 0.0))

    note_key = ""
    tags = []
    if last_miss and step_idx > 0:
        note_key = f"miss:{step_idx}"
        tags.append(f"🟡 **Cây vàng** ({miss_reason or 'Rớt Cache'})")
    if last_bloat and step_idx > 0:
        note_key = note_key or f"bloat:{step_idx}"
        tags.append(f"🟠 **Bloat +{_fmt_tok(last_delta)}**")
    if not tags and ctx >= 150_000:
        bucket = (ctx // 50_000) * 50_000
        note_key = f"ctx_milestone:{bucket}"
        tags.append(f"📈 **Ngữ cảnh chạm {_fmt_tok(ctx)}**")

    if not tags or not mark_post_invocation_seen(resolved_dir, conv_id, note_key):
        return {}

    line = (
        f"⚡ **KenShield Defender** (`#{step_idx}`) · {' · '.join(tags)} · "
        f"Fresh bước cuối **{_fmt_tok(last_fresh)}** · Cache **{cache_pct:.1f}%** · "
        f"Context **{_fmt_tok(ctx)}** · TTL **{_fmt_mmss(ttl_rem)}**"
    )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": line},
                }
            }
        ],
        "terminationBehavior": "",
    }


def _lookup_db_subagent(conv_id: str, db_path: Optional[Path] = None) -> bool:
    if not conv_id:
        return False
    target_db = db_path or (default_antigravity_dir() / "conversation_summaries.db")
    if not target_db.is_file():
        return False
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(f"file:{target_db.as_posix()}?mode=ro", uri=True, timeout=0.3)
        row = con.execute(
            "SELECT parent_conversation_id, nesting_depth FROM conversation_summaries WHERE conversation_id = ?",
            (conv_id,),
        ).fetchone()
        if not row:
            return False
        parent_id = str(row[0] or "").strip()
        depth = _safe_int(row[1], 0)
        return bool(parent_id or depth > 0)
    except sqlite3.Error:
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _is_plugin_dir(raw_path: str) -> bool:
    if not raw_path:
        return False
    norm = raw_path.replace("\\", "/").rstrip("/").lower()
    if norm.endswith("/.gemini/config/plugins/kv-cache-hud"):
        return True
    plugin_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if plugin_root:
        pr_norm = plugin_root.replace("\\", "/").rstrip("/").lower()
        if norm == pr_norm or norm.startswith(pr_norm + "/"):
            return True
    return False


def process_antigravity_session_start(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved_dir = resolve_data_dir(data_dir)
    pf = _load_preflight(resolved_dir)
    if not pf.config.master_enabled or not pf.config.session_skeleton_enabled:
        return {}

    conv_id = str(payload.get("conversationId") or "")
    topo_info = _read_worker_topology(resolved_dir, conv_id)
    if _detect_execution_context(payload, topo_info)["is_worker"]:
        return {}

    # Check Antigravity's read-only SQLite metadata where parent_conversation_id / nesting_depth actually live.
    if conv_id and _lookup_db_subagent(conv_id):
        return {}

    # Also check transcript head as secondary heuristic if present.
    raw_tp = str(payload.get("transcriptPath") or "").strip()
    if raw_tp:
        tp = Path(raw_tp)
        if tp.is_file():
            try:
                head = tp.read_text(encoding="utf-8", errors="ignore")[:2048]
                if '"parentConversationId"' in head or '"nestingDepth": 1' in head or '"nestingDepth":1' in head:
                    return {}
            except OSError:
                pass

    ws_paths = payload.get("workspacePaths")
    raw_ws = ""
    if isinstance(ws_paths, list) and ws_paths:
        raw_ws = str(ws_paths[0] or "").strip()
    if not raw_ws:
        cand_cwd = str(payload.get("cwd") or "").strip()
        if cand_cwd and not _is_plugin_dir(cand_cwd):
            raw_ws = cand_cwd
    if not raw_ws:
        return {}

    ws_dir = Path(raw_ws)
    if not ws_dir.is_dir():
        return {}

    from .ast_reader import build_repo_skeleton

    skel = build_repo_skeleton(ws_dir, max_depth=3, max_entries=70)
    if not skel.get("ok") or not skel.get("text"):
        return {}

    if conv_id:
        append_hook_event(
            resolved_dir,
            {
                "kind": "session_skeleton",
                "conversation_id": conv_id,
                "workspace": str(ws_dir),
                "est_tokens": int(skel.get("est_tokens", 0)),
                "entry_count": int(skel.get("entry_count", 0)),
                "ts": time.time(),
            },
        )
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        f"{skel['text']}\n\n"
                        "Use `code_outline` / `read_symbol` / `graph_impact` before reading large files."
                    ),
                }
            }
        ]
    }


def process_antigravity_stop(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    conv_id = str(payload.get("conversationId") or "")
    term_reason = str(payload.get("terminationReason") or "")
    cont_active = bool(payload.get("continuationActive", False))
    if conv_id:
        resolved_dir = resolve_data_dir(data_dir)
        if term_reason == "TERMINAL_CUSTOM_HOOK":
            record_terminal_hook_stop(resolved_dir, conv_id=conv_id)

        pf = _load_preflight(resolved_dir)
        topo_info = _read_worker_topology(resolved_dir, conv_id)
        is_worker = _detect_execution_context(payload, topo_info)["is_worker"]
        force_continue_resp: Optional[Dict[str, Any]] = None

        if (
            pf.config.master_enabled
            and pf.config.stop_verify_gate_enabled
            and term_reason == "NO_TOOL_CALL"
            and not cont_active
            and not is_worker
        ):
            unverified = consume_unverified_edits(resolved_dir, conv_id=conv_id, clear=True)
            if unverified:
                files_str = ", ".join(unverified[:5])
                should_force = pf.config.mode != "audit" and (
                    pf.config.mode == "strict" or pf.config.stop_verify_strict_continue
                )
                pf._append_event(
                    {
                        "ts": time.time(),
                        "source": "verify_gate",
                        "model_name": str(payload.get("modelName") or ""),
                        "decision": "WARN",
                        "rule_ids": ["UNVERIFIED_CODE_EDIT"],
                        "labels": [f"Chưa chạy test/build sau khi sửa: {files_str}"],
                        "snippet": files_str[:120],
                    }
                )
                append_hook_event(
                    resolved_dir,
                    {
                        "kind": "unverified_edit_stop",
                        "conversation_id": conv_id,
                        "files": unverified[:6],
                        "forced_continue": bool(should_force),
                        "ts": time.time(),
                    },
                )
                if should_force:
                    force_continue_resp = {
                        "decision": "continue",
                        "reason": (
                            f"[KenShield Verification Gate] Bạn vừa sửa mã nguồn ({files_str}) nhưng chưa chạy "
                            "lệnh kiểm chứng (test/build/lint) sau lần sửa cuối. Hãy chạy kiểm chứng tối thiểu rồi mới kết luận."
                        ),
                    }

        append_hook_event(
            resolved_dir,
            {
                "kind": "turn_stop",
                "conversation_id": conv_id,
                "termination_reason": term_reason,
                "fully_idle": bool(payload.get("fullyIdle", True)),
                "ts": time.time(),
            },
        )
        if force_continue_resp is not None:
            # Do NOT close/reset turn budget when forcing continuation inside the same turn.
            return force_continue_resp

        if not cont_active:
            mark_task_turn_closed(resolved_dir, conv_id=conv_id)
            if term_reason != "TERMINAL_CUSTOM_HOOK":
                mark_pre_invocation_turn_closed(resolved_dir, conv_id=conv_id)
    return {}


def process_claude_prompt_hook(
    payload: Dict[str, Any],
    data_dir: Optional[Path] = None,
) -> tuple[int, str]:
    prompt_text = str(payload.get("prompt") or payload.get("lastUserInput") or "")
    model_name = str(payload.get("model") or payload.get("modelName") or "claude")
    resolved_dir = resolve_data_dir(data_dir)
    pf = _load_preflight(resolved_dir)
    res = pf.evaluate(prompt_text, model_name=model_name, source="claude_hook", record_event=True)

    if str(res.get("decision")) == "BLOCK":
        return 2, _format_findings_markdown(res, blocked=True)
    return 0, ""


def main() -> None:
    parser = argparse.ArgumentParser(description="KV Cache HUD Lifecycle Hook Gate")
    parser.add_argument("--client", choices=("antigravity", "claude"), default="antigravity")
    parser.add_argument(
        "--event",
        choices=("SessionStart", "PreInvocation", "PostInvocation", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit"),
        default="PreInvocation",
    )
    parser.add_argument("--data-dir", type=str, default="")
    args = parser.parse_args()

    raw_data_dir = (args.data_dir or "").strip()
    data_dir = Path(raw_data_dir) if raw_data_dir else None
    raw_in = sys.stdin.read().strip()
    try:
        payload = json.loads(raw_in) if raw_in else {}
    except json.JSONDecodeError:
        payload = {}

    if args.client == "claude" or args.event == "UserPromptSubmit":
        code, err_msg = process_claude_prompt_hook(payload, data_dir=data_dir)
        if err_msg:
            sys.stderr.write(err_msg + "\n")
        sys.exit(code)

    event_name = str(payload.get("hookEventName") or args.event)
    if event_name == "SessionStart":
        out = process_antigravity_session_start(payload, data_dir=data_dir)
    elif event_name == "PreInvocation":
        out = process_antigravity_pre_invocation(payload, data_dir=data_dir)
    elif event_name == "PreToolUse":
        out = process_antigravity_pre_tool(payload, data_dir=data_dir)
    elif event_name == "PostToolUse":
        out = process_antigravity_post_tool(payload, data_dir=data_dir)
    elif event_name == "PostInvocation":
        out = process_antigravity_post_invocation(payload, data_dir=data_dir)
    elif event_name == "Stop":
        out = process_antigravity_stop(payload, data_dir=data_dir)
    else:
        out = {}

    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
