from __future__ import annotations

import json
import re
import shutil
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote

_RE_ISO_FRAC = re.compile(r"(\.\d{6})\d+")
_RE_MODEL_CHANGE = re.compile(r"`Model Selection` from .+?\s+to\s+([^\.\n]+)")
_RE_USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_RE_CREATED_AT = re.compile(r"^Created At:\s*(.+)$", re.MULTILINE)
_RE_COMPLETED_AT = re.compile(r"^Completed At:\s*(.+)$", re.MULTILINE)
_RE_CHECK_DONE = re.compile(r"^\s*[-*]\s+\[[xX]\]\s+")
_RE_CHECK_TODO = re.compile(r"^\s*[-*]\s+\[\s\]\s+")

DEFAULT_PROJECT_NAME = "Chưa gắn dự án"


_RE_DRIVE_PREFIX = re.compile(r"^/[A-Za-z]:(?:/|$)")
_MIN_VALID_YEAR = 2000


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default


def _interval_union_duration(intervals: List[Tuple[float, float]]) -> float:
    valid = [(s, e) for s, e in intervals if e >= s]
    if not valid:
        return 0.0
    valid.sort(key=lambda pair: (pair[0], pair[1]))
    total = 0.0
    cur_s, cur_e = valid[0]
    for s, e in valid[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    total += cur_e - cur_s
    return max(0.0, total)


def parse_workspace_uri(raw: str) -> Tuple[str, str]:
    s = (raw or "").strip()
    if not s:
        return "", DEFAULT_PROJECT_NAME
    uri = s
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list) and arr:
                uri = str(arr[0] or "").strip()
        except json.JSONDecodeError:
            pass
    if not uri:
        return "", DEFAULT_PROJECT_NAME
    decoded = unquote(uri)
    if decoded.lower().startswith("file://"):
        decoded = decoded[7:]
        # Strip leading slash only for Windows drive URIs (/d:/foo -> d:/foo); preserve POSIX /home/user/proj.
        if _RE_DRIVE_PREFIX.match(decoded):
            decoded = decoded[1:]
    decoded = decoded.replace("\\", "/")
    if decoded != "/":
        decoded = decoded.rstrip("/")
    if not decoded:
        return "", DEFAULT_PROJECT_NAME
    parts = [p for p in decoded.split("/") if p]
    project = parts[-1] if parts else DEFAULT_PROJECT_NAME
    return decoded, project


def _basename(path_str: str) -> str:
    cleaned = path_str.strip().strip('"').replace("\\", "/").rstrip("/")
    if not cleaned:
        return ""
    return cleaned.split("/")[-1]


def _summarize_tool_actions(tool_calls: Any, ts: float, step_index: int) -> List[Dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    actions: List[Dict[str, Any]] = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        path_val = ""
        for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
            v = args.get(key)
            if isinstance(v, str) and v.strip():
                path_val = v.strip().strip('"')
                break

        if name in ("edit_file", "replace_file_content", "multi_replace_file_content"):
            verb, target = "Sửa", _basename(path_val)
        elif name in ("write_file", "write_to_file"):
            verb, target = "Tạo", _basename(path_val)
        elif name in ("read_file", "view_file"):
            verb, target = "Đọc", _basename(path_val)
        elif name == "run_command":
            summary = str(args.get("toolSummary") or "").strip().strip('"')
            cmd = str(args.get("CommandLine") or "").strip().strip('"')
            target = summary or (cmd[:48] + ("..." if len(cmd) > 48 else ""))
            verb = "Chạy lệnh"
        elif name in ("invoke_subagent", "swarm"):
            target = str(args.get("Role") or args.get("TypeName") or args.get("name") or "").strip().strip('"')
            verb = "Gọi tác tử"
        else:
            verb = name
            target = _basename(path_val) if path_val else ""

        actions.append(
            {
                "ts": ts,
                "step_index": step_index,
                "tool": name,
                "verb": verb,
                "target": target,
                "file_path": path_val,
            }
        )
    return actions


def parse_iso_timestamp(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _RE_ISO_FRAC.sub(r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.year < _MIN_VALID_YEAR:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        ts = dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return None
    return ts if ts > 0.0 else None


def simplify_model_name(raw_name: str) -> str:
    name = raw_name.strip()
    if not name:
        return "Unknown"
    replacements = (
        ("Gemini 4 ", "G4 "),
        ("Gemini 3 ", "G3 "),
        ("Gemini 2.5 ", "G2.5 "),
    )
    for src, dst in replacements:
        if name.startswith(src):
            name = dst + name[len(src):]
            break
    return name


def _extract_user_preview(content: str) -> str:
    m = _RE_USER_REQ.search(content or "")
    text = (m.group(1) if m else (content or "")).strip()
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if len(first_line) > 72:
        return first_line[:69] + "..."
    return first_line


def _extract_tool_names(tool_calls: Any) -> List[str]:
    if not isinstance(tool_calls, list):
        return []
    names: List[str] = []
    for item in tool_calls:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return names


def _extract_touched_files(tool_calls: Any) -> List[str]:
    if not isinstance(tool_calls, list):
        return []
    files: List[str] = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        args = item.get("args")
        if not isinstance(args, dict):
            continue
        for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                cleaned = val.strip().strip('"')
                if cleaned and cleaned not in files:
                    files.append(cleaned)
                break
    return files


@dataclass
class StepRecord:
    step_index: int
    llm_step_num: int
    created_at: str
    timestamp: float
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    context_tokens: int
    cache_ratio: float
    fresh_ratio: float
    delta_context: int
    is_bloat: bool
    is_cache_miss: bool
    miss_reason: str
    model: str
    model_changed: bool
    gap_seconds: float
    tool_calls: List[str] = field(default_factory=list)
    touched_files: List[str] = field(default_factory=list)
    tool_local_s: float = 0.0
    ttfb_s: float = 0.0
    thinking_gen_s: float = 0.0
    monitor_s: float = 0.0
    total_latency_s: float = 0.0
    tok_per_s: float = 0.0
    long_gap_before: bool = False
    historical: bool = True
    endpoint_ip: str = ""
    status: str = "DONE"
    is_partial_miss: bool = False
    cache_drop_ratio: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_index": self.step_index,
            "llm_step_num": self.llm_step_num,
            "created_at": self.created_at,
            "timestamp": self.timestamp,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "output_tokens": self.output_tokens,
            "context_tokens": self.context_tokens,
            "cache_ratio": round(self.cache_ratio, 4),
            "fresh_ratio": round(self.fresh_ratio, 4),
            "delta_context": self.delta_context,
            "is_bloat": self.is_bloat,
            "is_cache_miss": self.is_cache_miss,
            "is_partial_miss": self.is_partial_miss,
            "cache_drop_ratio": round(self.cache_drop_ratio, 4),
            "miss_reason": self.miss_reason,
            "model": self.model,
            "model_changed": self.model_changed,
            "gap_seconds": round(self.gap_seconds, 2),
            "tool_calls": self.tool_calls,
            "touched_files": self.touched_files,
            "tool_local_s": round(self.tool_local_s, 2),
            "ttfb_s": round(self.ttfb_s, 2),
            "thinking_gen_s": round(self.thinking_gen_s, 2),
            "monitor_s": round(self.monitor_s, 2),
            "total_latency_s": round(self.total_latency_s, 2),
            "tok_per_s": round(self.tok_per_s, 1),
            "long_gap_before": self.long_gap_before,
            "historical": self.historical,
            "endpoint_ip": self.endpoint_ip,
            "status": self.status,
        }


@dataclass
class SessionLedger:
    session_id: str
    transcript_path: Path
    title: str = ""
    db_status: str = ""
    not_fully_idle: bool = False
    workspace: str = ""
    workspace_path: str = ""
    project_name: str = DEFAULT_PROJECT_NAME
    parent_session_id: str = ""
    agent_name: str = ""
    nesting_depth: int = 0
    preview: str = ""
    file_offset: int = 0
    file_mtime: float = 0.0
    file_ino: int = 0
    current_model: str = "Unknown"
    pending_model_change: bool = False
    steps: List[StepRecord] = field(default_factory=list)
    total_cache_read: int = 0
    total_fresh_input: int = 0
    total_output: int = 0
    cache_miss_count: int = 0
    bloat_count: int = 0
    last_touch_ts: float = 0.0
    last_event_type: str = ""
    last_event_ts: float = 0.0
    pending_hint: str = "IDLE"
    pending_tools: List[str] = field(default_factory=list)
    pending_hint_ts: float = 0.0
    pending_tool_dur_s: float = 0.0
    pending_tool_intervals: List[Tuple[float, float]] = field(default_factory=list)
    last_user_prompt: str = ""
    first_user_prompt: str = ""
    recent_files: List[str] = field(default_factory=list)
    recent_actions: List[Dict[str, Any]] = field(default_factory=list)
    checklist_done: int = 0
    checklist_total: int = 0
    checklist_source: str = ""
    _prev_generic_done_ts: float = 0.0
    _prev_user_ts: float = 0.0
    _model_before_last: str = ""
    _last_stat_ts: float = 0.0

    @property
    def is_running(self) -> bool:
        return self.db_status == "CASCADE_RUN_STATUS_RUNNING" or self.not_fully_idle

    def summary_dict(self, alias: str = "", tag: str = "") -> Dict[str, Any]:
        total_prompt = self.total_cache_read + self.total_fresh_input
        cache_pct = (self.total_cache_read / total_prompt * 100.0) if total_prompt > 0 else 0.0
        fresh_pct = (self.total_fresh_input / total_prompt * 100.0) if total_prompt > 0 else 0.0
        last_step = self.steps[-1] if self.steps else None
        return {
            "session_id": self.session_id,
            "title": alias or self.title or self.agent_name or self.session_id[:12],
            "raw_title": self.title or self.agent_name or self.session_id[:12],
            "alias": alias,
            "tag": tag,
            "db_status": self.db_status,
            "not_fully_idle": self.not_fully_idle,
            "is_running": self.is_running,
            "workspace": self.workspace,
            "workspace_path": self.workspace_path,
            "project_name": self.project_name or DEFAULT_PROJECT_NAME,
            "parent_session_id": self.parent_session_id,
            "agent_name": self.agent_name,
            "nesting_depth": self.nesting_depth,
            "file_mtime": self.file_mtime,
            "current_model": self.current_model,
            "llm_steps": len(self.steps),
            "total_cache_read": self.total_cache_read,
            "total_fresh_input": self.total_fresh_input,
            "total_output": self.total_output,
            "total_prompt": total_prompt,
            "cache_pct": round(cache_pct, 1),
            "fresh_pct": round(fresh_pct, 1),
            "cache_miss_count": self.cache_miss_count,
            "bloat_count": self.bloat_count,
            "current_context": last_step.context_tokens if last_step else 0,
            "last_touch_ts": self.last_touch_ts,
            "first_user_prompt": self.first_user_prompt,
            "last_user_prompt": self.last_user_prompt,
            "recent_files": list(self.recent_files[-6:]),
            "recent_actions": list(self.recent_actions[-5:]),
            "checklist_done": self.checklist_done,
            "checklist_total": self.checklist_total,
            "checklist_source": self.checklist_source,
            "pending_hint": self.pending_hint,
            "pending_tools": list(self.pending_tools),
        }


class TranscriptWatcher:
    def __init__(
        self,
        antigravity_dir: Path,
        ttl_seconds: float = 300.0,
        bloat_threshold: int = 15000,
        miss_ratio_threshold: float = 0.50,
        miss_min_prev_context: int = 10000,
        hidden_session_ids: Optional[Iterable[str]] = None,
        max_loaded_sessions: int = 120,
    ) -> None:
        self.antigravity_dir = antigravity_dir
        self.brain_dir = antigravity_dir / "brain"
        self.db_path = antigravity_dir / "conversation_summaries.db"
        self.ttl_seconds = ttl_seconds
        self.bloat_threshold = bloat_threshold
        self.miss_ratio_threshold = miss_ratio_threshold
        self.miss_min_prev_context = miss_min_prev_context
        self.max_loaded_sessions = max(10, int(max_loaded_sessions))
        self.hidden_sessions: Set[str] = {str(x) for x in (hidden_session_ids or []) if str(x).strip()}
        self.sessions: Dict[str, SessionLedger] = {}
        self._last_db_scan = 0.0
        self._last_discover_ts = 0.0
        self._disk_discovered_sids: Set[str] = set()
        self._db_meta: Dict[str, Dict[str, Any]] = {}
        self._checklist_cache: Dict[str, Tuple[float, int, int]] = {}

    def _refresh_db_metadata(self, now: float, force: bool = False) -> None:
        if not force and (now - self._last_db_scan) < 1.0:
            return
        self._last_db_scan = now
        if not self.db_path.exists():
            return
        con: Optional[sqlite3.Connection] = None
        try:
            # Read-only URI avoids acquiring write locks on Antigravity's WAL database.
            con = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=0.5)
            extended = True
            try:
                rows = con.execute(
                    "SELECT conversation_id, title, step_count, last_modified_time, "
                    "workspace_uris, status, not_fully_idle, "
                    "parent_conversation_id, agent_name, nesting_depth, preview "
                    "FROM conversation_summaries"
                ).fetchall()
            except sqlite3.OperationalError:
                extended = False
                rows = con.execute(
                    "SELECT conversation_id, title, step_count, last_modified_time, "
                    "workspace_uris, status, not_fully_idle "
                    "FROM conversation_summaries"
                ).fetchall()

            meta: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                cid, title, step_count, mtime_str, ws, status, not_idle = row[:7]
                parent_id = str(row[7] or "") if extended else ""
                agent_name = str(row[8] or "") if extended else ""
                depth = int(row[9] or 0) if extended else 0
                preview = str(row[10] or "") if extended else ""
                ws_str = str(ws or "")
                ws_path, proj_name = parse_workspace_uri(ws_str)
                meta[str(cid)] = {
                    "title": str(title or ""),
                    "step_count": int(step_count or 0),
                    "mtime_ts": parse_iso_timestamp(str(mtime_str or "")) or 0.0,
                    "workspace": ws_str,
                    "workspace_path": ws_path,
                    "project_name": proj_name,
                    "status": str(status or ""),
                    "not_fully_idle": bool(not_idle),
                    "parent_session_id": parent_id,
                    "agent_name": agent_name,
                    "nesting_depth": depth,
                    "preview": preview,
                }
            self._db_meta = meta
        except sqlite3.Error:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass

    def _discover_sessions(self, now: float = 0.0, force: bool = True) -> None:
        if not force and self.sessions and (now - self._last_discover_ts) < 2.0:
            return
        self._last_discover_ts = now
        if not self.brain_dir.exists():
            for sid in list(self._disk_discovered_sids):
                self.sessions.pop(sid, None)
            self._disk_discovered_sids.clear()
            return
        found: List[Tuple[float, str, Path]] = []
        present_sids: Set[str] = set()
        try:
            entries = list(self.brain_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            if not entry.is_dir():
                continue
            sid = entry.name
            if sid == "tempmediaStorage" or sid in self.hidden_sessions:
                continue
            tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tpath.stat()
            except OSError:
                continue
            present_sids.add(sid)
            found.append((st.st_mtime, sid, tpath))

        # Remove externally deleted disk-backed sessions cleanly without wiping synthetic in-memory ledgers.
        for sid in list(self._disk_discovered_sids):
            if sid not in present_sids:
                self.sessions.pop(sid, None)
                self._disk_discovered_sids.discard(sid)

        # Keep running sessions + most recently modified up to max_loaded_sessions.
        found.sort(
            key=lambda item: (
                self.is_session_running(item[1]),
                item[0],
            ),
            reverse=True,
        )
        keep_sids = {sid for _, sid, _ in found[: self.max_loaded_sessions]}
        for sid in list(self._disk_discovered_sids):
            if sid not in keep_sids:
                self.sessions.pop(sid, None)
                self._disk_discovered_sids.discard(sid)

        for mtime, sid, tpath in found[: self.max_loaded_sessions]:
            self._disk_discovered_sids.add(sid)
            if sid not in self.sessions:
                self.sessions[sid] = SessionLedger(session_id=sid, transcript_path=tpath, file_mtime=mtime)

    def _consume_line(self, ledger: SessionLedger, raw_line: str) -> Optional[StepRecord]:
        raw_line = raw_line.strip()
        if not raw_line:
            return None
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        ev_type = str(obj.get("type") or "")
        status = str(obj.get("status") or "")
        created_at = str(obj.get("created_at") or "")
        ts = parse_iso_timestamp(created_at) or ledger.last_event_ts or ledger.file_mtime
        content = str(obj.get("content") or "")

        m_model = _RE_MODEL_CHANGE.search(content)
        if m_model:
            new_model = simplify_model_name(m_model.group(1))
            if ledger.current_model != "Unknown" and new_model != ledger.current_model:
                ledger.pending_model_change = True
            ledger.current_model = new_model

        ledger.last_event_type = ev_type
        ledger.last_event_ts = ts

        if ev_type == "USER_INPUT":
            preview = _extract_user_preview(content)
            if preview:
                if not ledger.first_user_prompt:
                    ledger.first_user_prompt = preview
                ledger.last_user_prompt = preview
                if not ledger.title:
                    ledger.title = preview
            ledger._prev_user_ts = ts
            ledger.pending_hint = "WAITING_TPU"
            ledger.pending_tools = []
            ledger.pending_hint_ts = ts
            return None

        if ev_type == "GENERIC":
            m_c = _RE_CREATED_AT.search(content)
            m_d = _RE_COMPLETED_AT.search(content)
            t_start = parse_iso_timestamp(m_c.group(1)) if m_c else None
            t_done = parse_iso_timestamp(m_d.group(1)) if m_d else None
            if t_start and t_done and t_done >= t_start:
                ledger.pending_tool_intervals.append((t_start, t_done))
                ledger.pending_tool_dur_s = _interval_union_duration(ledger.pending_tool_intervals)
            done_ts = t_done or ts
            ledger._prev_generic_done_ts = done_ts
            ledger.pending_hint = "WAITING_TPU"
            ledger.pending_tools = []
            ledger.pending_hint_ts = done_ts
            return None

        if ev_type == "PLANNER_RESPONSE" and status in ("DONE", "ERROR"):
            raw_model = str(obj.get("model") or "").strip()
            if raw_model:
                norm_model = simplify_model_name(raw_model)
                if ledger.current_model != "Unknown" and norm_model != ledger.current_model:
                    ledger.pending_model_change = True
                ledger.current_model = norm_model

            in_tok = max(0, _safe_int(obj.get("input_tokens"), 0))
            cache_tok = max(0, _safe_int(obj.get("cache_read_tokens"), 0))
            out_tok = max(0, _safe_int(obj.get("output_tokens"), 0))
            step_idx = _safe_int(obj.get("step_index"), 0)
            tools = _extract_tool_names(obj.get("tool_calls")) if status == "DONE" else []
            touched_files = _extract_touched_files(obj.get("tool_calls")) if status == "DONE" else []
            if status == "DONE":
                self._record_recent_files(ledger, obj.get("tool_calls"))
                self._record_recent_actions(ledger, obj.get("tool_calls"), ts, step_idx)

            if status == "ERROR":
                ledger.pending_hint = "IDLE"
                ledger.pending_tools = []
                ledger.pending_hint_ts = ts
            elif tools:
                ledger.pending_hint = "TOOL_LOCAL"
                ledger.pending_tools = tools
                ledger.pending_hint_ts = ts
            else:
                ledger.pending_hint = "IDLE"
                ledger.pending_tools = []
                ledger.pending_hint_ts = ts

            if in_tok == 0 and cache_tok == 0 and out_tok == 0:
                ledger.pending_tool_intervals.clear()
                ledger.pending_tool_dur_s = 0.0
                return None

            prev = ledger.steps[-1] if ledger.steps else None
            context_tok = cache_tok + in_tok
            prev_context = prev.context_tokens if prev else 0
            delta_ctx = context_tok - prev_context if prev else context_tok
            gap_s = max(0.0, ts - prev.timestamp) if prev else 0.0

            cache_drop_ratio = 0.0
            is_full_miss = False
            is_partial_miss = False
            if prev and prev_context >= self.miss_min_prev_context:
                cache_drop_ratio = max(0.0, min(1.0, 1.0 - (cache_tok / prev_context)))
                is_full_miss = cache_tok < (prev_context * self.miss_ratio_threshold)
                if not is_full_miss:
                    dropped_tokens = prev_context - cache_tok
                    is_partial_miss = cache_drop_ratio >= 0.15 and dropped_tokens >= max(5000, int(prev_context * 0.15))

            is_miss = bool(is_full_miss or is_partial_miss)
            is_bloat = bool(prev and delta_ctx >= self.bloat_threshold)

            miss_reason = ""
            if is_miss:
                if ledger.pending_model_change:
                    miss_reason = "MODEL_CHANGE"
                elif gap_s >= self.ttl_seconds:
                    miss_reason = "TTL_TIMEOUT"
                elif is_partial_miss:
                    miss_reason = "PARTIAL_PREFIX_DROP"
                else:
                    miss_reason = "UNKNOWN_OR_ENDPOINT_SWITCH"
                ledger.cache_miss_count += 1
            if is_bloat:
                ledger.bloat_count += 1

            tool_s = _interval_union_duration(ledger.pending_tool_intervals) if ledger.pending_tool_intervals else ledger.pending_tool_dur_s
            ledger.pending_tool_intervals.clear()
            ledger.pending_tool_dur_s = 0.0

            wait_start = max(ledger._prev_generic_done_ts, ledger._prev_user_ts)
            if prev and wait_start < prev.timestamp:
                wait_start = prev.timestamp
            raw_wall = (ts - wait_start) if (wait_start > 0 and ts >= wait_start) else 0.0
            wall_s = raw_wall if raw_wall <= 3600.0 else 0.0
            # Historical transcript records do not expose network TTFB separately; report observed wall time honestly.
            ttfb_s = 0.0
            gen_s = wall_s
            tok_s = (out_tok / gen_s) if (out_tok > 0 and gen_s >= 0.2) else 0.0

            cache_ratio = (cache_tok / context_tok) if context_tok > 0 else 0.0
            fresh_ratio = (in_tok / context_tok) if context_tok > 0 else 0.0

            rec = StepRecord(
                step_index=step_idx,
                llm_step_num=len(ledger.steps) + 1,
                created_at=created_at,
                timestamp=ts,
                input_tokens=in_tok,
                cache_read_tokens=cache_tok,
                output_tokens=out_tok,
                context_tokens=context_tok,
                cache_ratio=cache_ratio,
                fresh_ratio=fresh_ratio,
                delta_context=delta_ctx,
                is_bloat=is_bloat,
                is_cache_miss=is_miss,
                miss_reason=miss_reason,
                model=ledger.current_model,
                model_changed=ledger.pending_model_change,
                gap_seconds=gap_s,
                tool_calls=tools,
                touched_files=touched_files,
                tool_local_s=tool_s,
                ttfb_s=ttfb_s,
                thinking_gen_s=gen_s,
                monitor_s=0.0,
                total_latency_s=wall_s + tool_s,
                tok_per_s=tok_s,
                long_gap_before=gap_s >= self.ttl_seconds,
                historical=True,
                status=status,
                is_partial_miss=is_partial_miss,
                cache_drop_ratio=cache_drop_ratio,
            )

            ledger.pending_model_change = False
            ledger.steps.append(rec)
            ledger.total_cache_read += cache_tok
            ledger.total_fresh_input += in_tok
            ledger.total_output += out_tok
            ledger.last_touch_ts = ts
            return rec

        return None

    @staticmethod
    def _record_recent_files(ledger: SessionLedger, tool_calls: Any) -> None:
        for cleaned in _extract_touched_files(tool_calls):
            if cleaned in ledger.recent_files:
                ledger.recent_files.remove(cleaned)
            ledger.recent_files.append(cleaned)
            if len(ledger.recent_files) > 12:
                ledger.recent_files.pop(0)

    @staticmethod
    def _record_recent_actions(
        ledger: SessionLedger,
        tool_calls: Any,
        ts: float,
        step_index: int,
    ) -> None:
        for act in _summarize_tool_actions(tool_calls, ts, step_index):
            ledger.recent_actions.append(act)
            if len(ledger.recent_actions) > 10:
                ledger.recent_actions.pop(0)

    @staticmethod
    def _apply_db_meta(ledger: SessionLedger, meta: Optional[Dict[str, Any]]) -> None:
        if not meta:
            return
        if meta["title"]:
            ledger.title = meta["title"]
        ledger.db_status = meta["status"]
        ledger.not_fully_idle = meta["not_fully_idle"]
        ledger.workspace = meta["workspace"]
        ledger.workspace_path = meta["workspace_path"]
        ledger.project_name = meta["project_name"] or DEFAULT_PROJECT_NAME
        ledger.parent_session_id = meta["parent_session_id"]
        ledger.agent_name = meta["agent_name"]
        ledger.nesting_depth = meta["nesting_depth"]
        ledger.preview = meta["preview"]

    def _scan_checklist(self, ledger: SessionLedger) -> None:
        candidates: List[Path] = []
        try:
            session_dir = ledger.transcript_path.parents[2]
            if session_dir.exists():
                for p in session_dir.iterdir():
                    if p.is_file() and p.suffix.lower() == ".md":
                        candidates.append(p)
        except (IndexError, OSError):
            pass

        extra_md = 0
        for fp in reversed(ledger.recent_files):
            if extra_md >= 2:
                break
            if fp.lower().endswith(".md"):
                p = Path(fp)
                if p not in candidates:
                    candidates.append(p)
                    extra_md += 1

        best_done = 0
        best_total = 0
        best_source = ""
        for md_path in candidates:
            try:
                st = md_path.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > 131072:
                continue
            key = str(md_path)
            cached = self._checklist_cache.get(key)
            if cached and cached[0] == st.st_mtime:
                done_c, total_c = cached[1], cached[2]
            else:
                try:
                    text = md_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                done_c = 0
                todo_c = 0
                for line in text.splitlines():
                    if _RE_CHECK_DONE.match(line):
                        done_c += 1
                    elif _RE_CHECK_TODO.match(line):
                        todo_c += 1
                total_c = done_c + todo_c
                if len(self._checklist_cache) > 400:
                    self._checklist_cache.clear()
                self._checklist_cache[key] = (st.st_mtime, done_c, total_c)

            if total_c > best_total:
                best_done = done_c
                best_total = total_c
                best_source = md_path.name

        ledger.checklist_done = best_done
        ledger.checklist_total = best_total
        ledger.checklist_source = best_source

    def _sync_session(self, ledger: SessionLedger, now: float = 0.0, force: bool = True) -> List[StepRecord]:
        new_steps: List[StepRecord] = []
        meta = self._db_meta.get(ledger.session_id)
        self._apply_db_meta(ledger, meta)

        # Throttle stat() I/O on old idle sessions during high-frequency polling.
        if (
            not force
            and ledger.file_offset > 0
            and not ledger.is_running
            and (now - ledger.file_mtime) > 900.0
            and (now - ledger._last_stat_ts) < 5.0
        ):
            return new_steps
        ledger._last_stat_ts = now

        try:
            st = ledger.transcript_path.stat()
        except OSError:
            if ledger.session_id in self._disk_discovered_sids:
                self.sessions.pop(ledger.session_id, None)
                self._disk_discovered_sids.discard(ledger.session_id)
            return new_steps

        cur_ino = int(getattr(st, "st_ino", 0) or 0)
        file_replaced = bool(cur_ino and ledger.file_ino and cur_ino != ledger.file_ino)
        if st.st_size < ledger.file_offset or file_replaced:
            # File truncated or replaced in-place without shrinkage; rebuild cleanly from start.
            sid = ledger.session_id
            tpath = ledger.transcript_path
            ledger = SessionLedger(session_id=sid, transcript_path=tpath)
            self._apply_db_meta(ledger, meta)
            self.sessions[sid] = ledger

        ledger.file_mtime = st.st_mtime
        ledger.file_ino = cur_ino
        if st.st_size == ledger.file_offset:
            return new_steps

        try:
            with ledger.transcript_path.open("rb") as f:
                f.seek(ledger.file_offset)
                chunk = f.read()
                if not chunk:
                    return new_steps
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    return new_steps
                complete_bytes = chunk[: last_nl + 1]
                ledger.file_offset += len(complete_bytes)
        except OSError:
            return new_steps

        for line in complete_bytes.decode("utf-8", errors="replace").splitlines():
            rec = self._consume_line(ledger, line)
            if rec is not None:
                new_steps.append(rec)

        self._scan_checklist(ledger)
        return new_steps

    def get_descendant_ids(self, root_sid: str) -> List[str]:
        children_map: Dict[str, List[str]] = {}
        for sid, ledger in self.sessions.items():
            if ledger.parent_session_id:
                children_map.setdefault(ledger.parent_session_id, []).append(sid)
        visited: Set[str] = {root_sid}
        result: List[str] = []
        queue: deque[str] = deque(children_map.get(root_sid, []))
        while queue:
            cid = queue.popleft()
            if cid in visited:
                continue
            visited.add(cid)
            result.append(cid)
            for nxt in children_map.get(cid, []):
                if nxt not in visited:
                    queue.append(nxt)
        return result

    def is_session_running(self, sid: str) -> bool:
        ledger = self.sessions.get(sid)
        if ledger and ledger.is_running:
            return True
        meta = self._db_meta.get(sid)
        if meta and (meta["status"] == "CASCADE_RUN_STATUS_RUNNING" or meta["not_fully_idle"]):
            return True
        return False

    def hide_sessions(self, session_ids: Iterable[str]) -> Dict[str, Any]:
        deleted: List[str] = []
        skipped_running: List[str] = []
        errors: List[str] = []
        for raw_sid in session_ids:
            sid = str(raw_sid or "").strip()
            if not sid:
                continue
            if self.is_session_running(sid):
                skipped_running.append(sid)
                continue
            self.hidden_sessions.add(sid)
            self.sessions.pop(sid, None)
            deleted.append(sid)
        return {"deleted_ids": deleted, "skipped_running": skipped_running, "errors": errors}

    def purge_sessions_disk(self, session_ids: Iterable[str]) -> Dict[str, Any]:
        deleted: List[str] = []
        skipped_running: List[str] = []
        errors: List[str] = []
        brain_root = self.brain_dir.resolve()
        for raw_sid in session_ids:
            sid = str(raw_sid or "").strip()
            if not sid:
                continue
            if "/" in sid or "\\" in sid or ".." in sid:
                errors.append(f"Invalid session id: {sid}")
                continue
            if self.is_session_running(sid):
                skipped_running.append(sid)
                continue
            target = (self.brain_dir / sid).resolve()
            if target.parent != brain_root:
                errors.append(f"Unsafe target path for {sid}")
                continue
            if target.exists():
                try:
                    shutil.rmtree(target)
                except OSError as exc:
                    errors.append(f"{sid}: {exc}")
                    continue
            self.sessions.pop(sid, None)
            self.hidden_sessions.discard(sid)
            deleted.append(sid)
        return {"deleted_ids": deleted, "skipped_running": skipped_running, "errors": errors}

    def restore_hidden_sessions(self, session_ids: Optional[Iterable[str]] = None) -> List[str]:
        if session_ids is None:
            restored = sorted(self.hidden_sessions)
            self.hidden_sessions.clear()
            return restored
        restored = []
        for raw_sid in session_ids:
            sid = str(raw_sid or "").strip()
            if sid in self.hidden_sessions:
                self.hidden_sessions.discard(sid)
                restored.append(sid)
        return restored

    def poll(self, now: float, force_db: bool = False) -> Dict[str, List[StepRecord]]:
        self._refresh_db_metadata(now, force=force_db)
        self._discover_sessions(now=now, force=force_db or not self.sessions)
        updated: Dict[str, List[StepRecord]] = {}
        for sid in list(self.sessions.keys()):
            ledger = self.sessions.get(sid)
            if ledger is None:
                continue
            new_steps = self._sync_session(ledger, now=now, force=force_db)
            if new_steps:
                updated[sid] = new_steps
        return updated

    def pick_active_session_id(self, auto_follow: bool, pinned_id: str) -> str:
        if not self.sessions:
            return ""
        if not auto_follow and pinned_id in self.sessions:
            return pinned_id

        running = [s for s in self.sessions.values() if s.is_running]
        if running:
            running.sort(key=lambda s: s.file_mtime, reverse=True)
            return running[0].session_id

        ordered = sorted(self.sessions.values(), key=lambda s: s.file_mtime, reverse=True)
        return ordered[0].session_id
