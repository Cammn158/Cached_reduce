from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import random
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .config import default_antigravity_dir, project_root_dir

_CMD_FILTER_WRAP_B64_RE = re.compile(
    r"kv_cache_hud\.cmd_filter\b.*?--cmd-b64\s+['\"]?([A-Za-z0-9+/=]+)['\"]?",
    re.IGNORECASE,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

SNAPSHOT_FILENAME = "hud_snapshot.json"
EVENTS_FILENAME = "hook_events.jsonl"
CONV_STATE_DIRNAME = "conv_state"
DOOM_LOOP_FILENAME = "doom_loop_state.json"
POST_INV_SEEN_FILENAME = "post_inv_seen.json"
READ_CACHE_FILENAME = "read_cache_state.json"
TASK_BUDGET_FILENAME = "task_budget_state.json"
VERIFY_STATE_FILENAME = "verify_state.json"
COLD_CACHE_STATE_FILENAME = "cold_cache_state.json"
MAX_EVENTS_BYTES = 262_144
_FULL_FILE_END_LINE = 999_999_999
_TOOL_READ_MAX_LINES = 800
_TOOL_READ_MAX_BYTES = 46_080
_SHARD_PRUNE_TRIGGER = 80
_SHARD_PRUNE_KEEP = 60
_CODE_EXTENSIONS = {
    ".py", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".ino",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".go", ".rs", ".java", ".cs", ".kt", ".swift",
}
_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".pdf",
    ".mp4", ".mp3", ".wav", ".ogg", ".webm",
    ".exe", ".dll", ".so", ".dylib", ".zip", ".gz", ".tar", ".7z",
    ".sqlite", ".db", ".pyc", ".pyd", ".wasm",
}


def _read_json_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    for attempt in range(3):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except PermissionError:
            if attempt < 2:
                time.sleep(0.01 * (attempt + 1))
                continue
            return {}
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    # Unique temp filename + brief retry avoids WinError 5/32 collisions across concurrent Swarm workers.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except OSError:
                if attempt < 4:
                    time.sleep(0.015 * (attempt + 1))
                    continue
    except OSError:
        pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _conv_shard_path(data_dir: Path, kind: str, conv_id: str) -> Path:
    digest = hashlib.sha1(conv_id.encode("utf-8")).hexdigest()[:16]
    return data_dir / CONV_STATE_DIRNAME / f"{kind}_{digest}.json"


@contextlib.contextmanager
def _file_lock(lock_path: Path, timeout_s: float = 0.5) -> Iterator[None]:
    fh = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fh.seek(0)
                if sys.platform == "win32":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.006)
    except OSError:
        fh = None
    try:
        yield
    finally:
        if fh is not None:
            if locked:
                try:
                    fh.seek(0)
                    if sys.platform == "win32":
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


@contextlib.contextmanager
def _conv_lock(data_dir: Path, kind: str, conv_id: str, timeout_s: float = 0.5) -> Iterator[None]:
    if not conv_id:
        yield
        return
    lock_path = _conv_shard_path(data_dir, kind, conv_id).with_suffix(".lock")
    with _file_lock(lock_path, timeout_s=timeout_s):
        yield


def _prune_conv_shards(shard_dir: Path, kind: str) -> None:
    now = time.time()
    try:
        # Clean orphaned .tmp and stale .lock files (>600s old) left by crashed workers.
        for orphan_pat in (f"{kind}_*.tmp", f"{kind}_*.lock"):
            for fp in shard_dir.glob(orphan_pat):
                try:
                    if (now - fp.stat().st_mtime) > 600.0:
                        fp.unlink(missing_ok=True)
                except OSError:
                    pass

        files = list(shard_dir.glob(f"{kind}_*.json"))
        if len(files) <= _SHARD_PRUNE_TRIGGER:
            return
        dated: List[Tuple[float, Path]] = []
        for f in files:
            try:
                dated.append((f.stat().st_mtime, f))
            except OSError:
                continue
        dated.sort(key=lambda item: item[0], reverse=True)
        for _, old_path in dated[_SHARD_PRUNE_KEEP:]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
            lock_pair = old_path.with_suffix(".lock")
            try:
                if lock_pair.exists() and (now - lock_pair.stat().st_mtime) > 30.0:
                    lock_pair.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _read_conv_entry(data_dir: Path, kind: str, legacy_filename: str, conv_id: str) -> Dict[str, Any]:
    if not conv_id:
        return {}
    shard = _conv_shard_path(data_dir, kind, conv_id)
    if shard.is_file():
        return _read_json_dict(shard)
    legacy = _read_json_dict(data_dir / legacy_filename)
    entry = legacy.get(conv_id)
    return dict(entry) if isinstance(entry, dict) else {}


def _write_conv_entry(data_dir: Path, kind: str, conv_id: str, entry: Dict[str, Any]) -> None:
    if not conv_id:
        return
    shard = _conv_shard_path(data_dir, kind, conv_id)
    was_new = not shard.exists()
    payload = dict(entry)
    payload.setdefault("conv_id", conv_id)
    payload.setdefault("updated_ts", time.time())
    _write_json_atomic(shard, payload)
    if was_new:
        _prune_conv_shards(shard.parent, kind)


def compute_prompt_hash(prompt_text: str) -> str:
    cleaned = (prompt_text or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:16]


def _can_trip_cold_cache_breaker(
    entry: Dict[str, Any],
    touch_ts: float,
    user_step_idx: int,
    prompt_hash: str,
    ts: float,
) -> bool:
    if not entry:
        return True

    t_ts = round(float(touch_ts or 0.0), 3)
    u_idx = int(user_step_idx or 0)
    p_hash = str(prompt_hash or "")

    term_stop_at = float(entry.get("terminal_hook_stop_at", 0.0))
    if term_stop_at > 0.0:
        stop_touch = float(entry.get("terminal_hook_touch_ts", 0.0))
        stop_step = int(entry.get("terminal_hook_user_step_idx", 0))
        has_newer_step = u_idx > 0 and stop_step > 0 and u_idx > stop_step
        touch_ref = max(stop_touch, term_stop_at)
        touch_advanced = t_ts > 0.0 and t_ts > (touch_ref + 1.0)
        if not (has_newer_step or touch_advanced):
            return False

    blocked_at = float(entry.get("blocked_at", 0.0))
    if blocked_at > 0.0:
        prev_touch = float(entry.get("blocked_touch_ts", 0.0))
        prev_step = int(entry.get("blocked_user_step_idx", 0))
        prev_hash = str(entry.get("blocked_prompt_hash", ""))
        has_newer_step = u_idx > 0 and prev_step > 0 and u_idx > prev_step
        # A subsequent PLANNER_RESPONSE advances last_touch_ts into a brand-new cycle -> re-arm even for repeated prompts.
        touch_advanced = t_ts > 0.0 and prev_touch > 0.0 and t_ts > (prev_touch + 1.0)

        if not touch_advanced:
            if u_idx > 0 and prev_step > 0 and u_idx <= prev_step:
                return False
            if p_hash and prev_hash and p_hash == prev_hash and not has_newer_step:
                return False
            if t_ts > 0.0 and prev_touch > 0.0 and t_ts <= (prev_touch + 1.0) and not has_newer_step:
                return False
            if t_ts <= 0.0 and u_idx <= 0 and not p_hash and (ts - blocked_at) < 30.0:
                return False

    return True


def check_cold_cache_circuit_breaker(
    data_dir: Path,
    conv_id: str,
    touch_ts: float,
    user_step_idx: int,
    prompt_hash: str,
    now: Optional[float] = None,
    shard_kind: str = "cold_cache",
) -> bool:
    """Return True if a hard block is allowed; False if the circuit breaker is already tripped."""
    if not conv_id:
        return False
    ts = now if now is not None else time.time()
    legacy_file = COLD_CACHE_STATE_FILENAME if shard_kind == "cold_cache" else f"{shard_kind}_state.json"
    with _conv_lock(data_dir, shard_kind, conv_id):
        entry = _read_conv_entry(data_dir, shard_kind, legacy_file, conv_id)
        return _can_trip_cold_cache_breaker(entry, touch_ts, user_step_idx, prompt_hash, ts)


def try_trip_cold_cache_circuit_breaker(
    data_dir: Path,
    conv_id: str,
    touch_ts: float,
    user_step_idx: int,
    prompt_hash: str,
    kind: str = "cold_cache",
    now: Optional[float] = None,
    shard_kind: str = "cold_cache",
) -> bool:
    """Atomically check circuit breaker and record a block if allowed. Returns True if caller owns the block."""
    if not conv_id:
        return False
    ts = now if now is not None else time.time()
    legacy_file = COLD_CACHE_STATE_FILENAME if shard_kind == "cold_cache" else f"{shard_kind}_state.json"
    with _conv_lock(data_dir, shard_kind, conv_id):
        entry = _read_conv_entry(data_dir, shard_kind, legacy_file, conv_id)
        if not _can_trip_cold_cache_breaker(entry, touch_ts, user_step_idx, prompt_hash, ts):
            return False
        entry.update(
            {
                "blocked_touch_ts": round(float(touch_ts or 0.0), 3),
                "blocked_user_step_idx": int(user_step_idx or 0),
                "blocked_prompt_hash": str(prompt_hash or ""),
                "blocked_kind": str(kind or "cold_cache"),
                "blocked_at": ts,
                "updated_ts": ts,
            }
        )
        _write_conv_entry(data_dir, shard_kind, conv_id, entry)
        return True


def record_cold_cache_block(
    data_dir: Path,
    conv_id: str,
    touch_ts: float,
    user_step_idx: int,
    prompt_hash: str,
    kind: str = "cold_cache",
    now: Optional[float] = None,
    shard_kind: str = "cold_cache",
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    legacy_file = COLD_CACHE_STATE_FILENAME if shard_kind == "cold_cache" else f"{shard_kind}_state.json"
    with _conv_lock(data_dir, shard_kind, conv_id):
        entry = _read_conv_entry(data_dir, shard_kind, legacy_file, conv_id)
        entry.update(
            {
                "blocked_touch_ts": round(float(touch_ts or 0.0), 3),
                "blocked_user_step_idx": int(user_step_idx or 0),
                "blocked_prompt_hash": str(prompt_hash or ""),
                "blocked_kind": str(kind or "cold_cache"),
                "blocked_at": ts,
                "updated_ts": ts,
            }
        )
        _write_conv_entry(data_dir, shard_kind, conv_id, entry)


def record_dlp_block(
    data_dir: Path,
    conv_id: str,
    now: Optional[float] = None,
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "cold_cache", conv_id):
        entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)
        entry["last_dlp_block_at"] = ts
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "cold_cache", conv_id, entry)


def mark_cold_cache_warned(
    data_dir: Path,
    conv_id: str,
    touch_ts: float,
    user_step_idx: int = 0,
    now: Optional[float] = None,
) -> bool:
    """Return True if not yet warned for this (conv_id, touch_ts, user_step_idx) and mark it warned."""
    if not conv_id:
        return False
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "cold_cache", conv_id):
        entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)

        t_ts = round(float(touch_ts or 0.0), 3)
        u_idx = int(user_step_idx or 0)
        prev_warn_ts = float(entry.get("warned_touch_ts", 0.0))
        prev_warn_step = int(entry.get("warned_user_step_idx", 0))
        if t_ts > 0.0 and prev_warn_ts > 0.0 and abs(t_ts - prev_warn_ts) <= 0.01:
            return False
        if t_ts <= 0.0 and u_idx > 0 and prev_warn_step == u_idx:
            return False

        entry["warned_touch_ts"] = t_ts
        entry["warned_user_step_idx"] = u_idx
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "cold_cache", conv_id, entry)
        return True


def record_terminal_hook_stop(
    data_dir: Path,
    conv_id: str,
    now: Optional[float] = None,
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "cold_cache", conv_id):
        entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)
        last_dlp = float(entry.get("last_dlp_block_at", 0.0))
        last_cold = float(entry.get("blocked_at", 0.0))
        if last_dlp > last_cold and (ts - last_dlp) < 30.0:
            return

        stop_touch = float(entry.get("blocked_touch_ts", 0.0))
        if stop_touch <= 0.0:
            snap = read_hud_snapshot(data_dir, max_age_s=0.0)
            if isinstance(snap, dict):
                sinfo = (snap.get("sessions") or {}).get(conv_id)
                if isinstance(sinfo, dict):
                    stop_touch = round(float(sinfo.get("last_touch_ts", 0.0) or 0.0), 3)

        entry["terminal_hook_stop_at"] = ts
        entry["terminal_hook_touch_ts"] = stop_touch
        entry["terminal_hook_user_step_idx"] = int(entry.get("blocked_user_step_idx", 0))
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "cold_cache", conv_id, entry)


def get_pre_invocation_eval_state(data_dir: Path, conv_id: str) -> Dict[str, Any]:
    if not conv_id:
        return {"eval_prompt_hash": "", "eval_user_step_idx": 0, "eval_turn_closed": False}
    entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)
    return {
        "eval_prompt_hash": str(entry.get("eval_prompt_hash", "")),
        "eval_user_step_idx": int(entry.get("eval_user_step_idx", 0) or 0),
        "eval_turn_closed": bool(entry.get("eval_turn_closed", False)),
    }


def mark_pre_invocation_evaluated(
    data_dir: Path,
    conv_id: str,
    prompt_hash: str,
    user_step_idx: int,
    now: Optional[float] = None,
) -> bool:
    """Return True if this (conv_id, prompt_hash, user_step_idx) has not been evaluated in the current turn."""
    if not conv_id:
        return True
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "cold_cache", conv_id):
        entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)

        p_hash = str(prompt_hash or "")
        u_idx = int(user_step_idx or 0)
        turn_closed = bool(entry.get("eval_turn_closed", False))
        prev_hash = str(entry.get("eval_prompt_hash", ""))
        prev_step = int(entry.get("eval_user_step_idx", 0))

        if not turn_closed:
            if u_idx > 0 and prev_step > 0:
                if u_idx == prev_step and p_hash == prev_hash:
                    return False
            elif p_hash and p_hash == prev_hash:
                return False

        entry["eval_prompt_hash"] = p_hash
        entry["eval_user_step_idx"] = u_idx
        entry["eval_turn_closed"] = False
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "cold_cache", conv_id, entry)
        return True


def mark_pre_invocation_turn_closed(
    data_dir: Path,
    conv_id: str,
    now: Optional[float] = None,
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "cold_cache", conv_id):
        entry = _read_conv_entry(data_dir, "cold_cache", COLD_CACHE_STATE_FILENAME, conv_id)
        if not entry:
            return
        entry["eval_turn_closed"] = True
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "cold_cache", conv_id, entry)


def _unwrap_cmd_filter_command(raw_cmd: str) -> str:
    m = _CMD_FILTER_WRAP_B64_RE.search(raw_cmd or "")
    if not m:
        return raw_cmd
    try:
        decoded = base64.b64decode(m.group(1).encode("ascii")).decode("utf-8", errors="replace")
        return decoded if decoded.strip() else raw_cmd
    except Exception:
        return raw_cmd


def normalize_tool_signature(tool_name: str, args: Dict[str, Any]) -> str:
    low = (tool_name or "").strip().lower()
    if low == "run_command":
        raw_cmd = str(args.get("CommandLine") or args.get("command") or "")
        unwrapped = _unwrap_cmd_filter_command(raw_cmd)
        cmd = " ".join(unwrapped.split())
        if len(cmd) <= 96:
            return f"run_command:{cmd}"
        digest = hashlib.sha1(cmd.encode("utf-8")).hexdigest()[:10]
        return f"run_command:{cmd[:84]}:{digest}"
    if low == "call_mcp_tool":
        srv = str(args.get("ServerName") or "").strip().lower()
        tname = str(args.get("ToolName") or "").strip().lower()
        nested = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
        hint = ""
        for k in ("path", "symbol", "target", "action", "session_id", "query"):
            v = str(nested.get(k) or "").strip()
            if v:
                hint = v.replace("\\", "/").lower()[:64]
                break
        return f"call_mcp_tool:{srv}:{tname}:{hint}"
    if low == "search_web":
        q = " ".join(str(args.get("query") or "").split()).lower()
        return f"search_web:{q[:80]}"
    for key in ("Path", "AbsolutePath", "TargetFile", "file_path"):
        val = str(args.get(key) or "").strip()
        if val:
            return f"{low}:{val.replace('\\', '/').lower()}"
    return f"{low}:{','.join(sorted(str(k) for k in args.keys()))}"


def record_doom_loop_outcome(
    data_dir: Path,
    conv_id: str,
    signature: str,
    failed: bool,
    now: Optional[float] = None,
) -> int:
    if not conv_id or not signature:
        return 0
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "doom_loop", conv_id):
        conv = _read_conv_entry(data_dir, "doom_loop", DOOM_LOOP_FILENAME, conv_id)
        streaks = conv.get("streaks")
        if not isinstance(streaks, dict):
            streaks = {}

        if failed:
            entry = streaks.get(signature)
            count = int(entry.get("count", 0)) + 1 if isinstance(entry, dict) else 1
            streaks[signature] = {
                "count": count,
                "last_ts": ts,
                "asked_at": int(entry.get("asked_at", 0)) if isinstance(entry, dict) else 0,
            }
        else:
            streaks.pop(signature, None)
            count = 0

        conv["streaks"] = streaks
        conv["updated_ts"] = ts
        _write_conv_entry(data_dir, "doom_loop", conv_id, conv)
        return count


def check_doom_loop_streak(
    data_dir: Path,
    conv_id: str,
    signature: str,
    threshold: int = 3,
    window_s: float = 600.0,
    now: Optional[float] = None,
) -> int:
    if not conv_id or not signature or threshold <= 0:
        return 0
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "doom_loop", conv_id):
        conv = _read_conv_entry(data_dir, "doom_loop", DOOM_LOOP_FILENAME, conv_id)
        streaks = conv.get("streaks")
        if not isinstance(streaks, dict):
            return 0
        entry = streaks.get(signature)
        if not isinstance(entry, dict):
            return 0
        last_ts = float(entry.get("last_ts", 0.0))
        if (ts - last_ts) > window_s:
            return 0
        count = int(entry.get("count", 0))
        asked_at = int(entry.get("asked_at", 0))
        if count >= threshold and count > asked_at:
            entry["asked_at"] = count
            streaks[signature] = entry
            conv["streaks"] = streaks
            conv["updated_ts"] = ts
            _write_conv_entry(data_dir, "doom_loop", conv_id, conv)
            return count
        return 0


def mark_post_invocation_seen(data_dir: Path, conv_id: str, key: str) -> bool:
    """Returns True if this (conv_id, key) was NOT seen yet and marks it as seen."""
    if not conv_id or not key:
        return False
    with _conv_lock(data_dir, "post_inv_seen", conv_id):
        entry = _read_conv_entry(data_dir, "post_inv_seen", POST_INV_SEEN_FILENAME, conv_id)
        keys = list(entry.get("keys") or [])
        if key in keys:
            return False
        ts = time.time()
        keys.append(key)
        entry["keys"] = keys[-20:]
        entry["ts"] = ts
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "post_inv_seen", conv_id, entry)
        return True


def resolve_read_target(args: Dict[str, Any], cwd: str = "") -> Optional[Tuple[Path, int, int]]:
    if not isinstance(args, dict):
        return None
    raw_offset = args.get("ByteOffset", args.get("byte_offset"))
    try:
        if raw_offset is not None and int(raw_offset) > 0:
            return None
    except (TypeError, ValueError):
        pass
    raw_path = str(args.get("Path") or args.get("AbsolutePath") or args.get("file_path") or "").strip()
    if not raw_path:
        return None
    target = Path(raw_path)
    if not target.is_absolute() and cwd:
        target = Path(cwd) / target
    raw_start = args.get("StartLine", args.get("start_line"))
    raw_end = args.get("EndLine", args.get("end_line"))
    try:
        start_line = max(1, int(raw_start)) if raw_start is not None else 1
    except (TypeError, ValueError):
        start_line = 1
    try:
        end_line = max(start_line, int(raw_end)) if raw_end is not None else _FULL_FILE_END_LINE
    except (TypeError, ValueError):
        end_line = _FULL_FILE_END_LINE
    return target, start_line, end_line


def _is_binary_file(target_path: Path) -> bool:
    if target_path.suffix.lower() in _BINARY_EXTENSIONS:
        return True
    try:
        with target_path.open("rb") as fh:
            head = fh.read(4096)
        return b"\x00" in head
    except OSError:
        return False


def _estimate_effective_read_end(
    target_path: Path,
    start_line: int,
    requested_end: int,
    file_size: int,
) -> int:
    # Account for Antigravity read_file truncation (800 lines or 46,080 bytes + "123: " line-number prefix overhead).
    capped_by_lines = min(requested_end, start_line + _TOOL_READ_MAX_LINES - 1)
    try:
        with target_path.open("rb") as fh:
            line_no = 0
            bytes_in_window = 0
            last_fit_line = start_line
            truncated = False
            for raw_line in fh:
                line_no += 1
                if line_no < start_line:
                    continue
                if line_no > capped_by_lines:
                    truncated = True
                    break
                prefix_bytes = len(str(line_no)) + 2  # "<line_no>: " formatting added by Antigravity tool output
                bytes_in_window += len(raw_line) + prefix_bytes
                if bytes_in_window > _TOOL_READ_MAX_BYTES:
                    truncated = True
                    break
                last_fit_line = line_no
    except OSError:
        return capped_by_lines if requested_end < _FULL_FILE_END_LINE else start_line + _TOOL_READ_MAX_LINES - 1

    if requested_end >= _FULL_FILE_END_LINE and not truncated:
        return _FULL_FILE_END_LINE
    return max(start_line, last_fit_line)


def record_pending_read_cap(
    data_dir: Path,
    conv_id: str,
    target_path: Path,
    max_end_line: int,
    tool_id: str = "",
    now: Optional[float] = None,
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "read_cache", conv_id):
        conv = _read_conv_entry(data_dir, "read_cache", READ_CACHE_FILENAME, conv_id)
        caps = conv.get("pending_caps")
        if not isinstance(caps, dict):
            caps = {}
        key = tool_id or _norm_path_key(target_path)
        caps[key] = {"path": _norm_path_key(target_path), "end_line": max(1, int(max_end_line)), "ts": ts}
        if len(caps) > 20:
            ordered = sorted(caps.items(), key=lambda kv: float((kv[1] or {}).get("ts", 0.0)), reverse=True)
            caps = dict(ordered[:12])
        conv["pending_caps"] = caps
        conv["updated_ts"] = ts
        _write_conv_entry(data_dir, "read_cache", conv_id, conv)


def _norm_path_key(path: Path) -> str:
    try:
        norm = str(path.resolve()).replace("\\", "/")
    except OSError:
        norm = str(path).replace("\\", "/")
    if os.name == "nt" or sys.platform == "win32":
        return norm.lower()
    return norm


def record_successful_read(
    data_dir: Path,
    conv_id: str,
    target_path: Path,
    start_line: int,
    end_line: int,
    step_idx: int = 0,
    now: Optional[float] = None,
    tool_id: str = "",
) -> None:
    if not conv_id or not target_path.is_file() or _is_binary_file(target_path):
        return
    try:
        st = target_path.stat()
    except OSError:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "read_cache", conv_id):
        conv = _read_conv_entry(data_dir, "read_cache", READ_CACHE_FILENAME, conv_id)
        files = conv.get("files")
        if not isinstance(files, dict):
            files = {}

        key = _norm_path_key(target_path)
        effective_end = _estimate_effective_read_end(target_path, int(start_line), int(end_line), st.st_size)

        caps = conv.get("pending_caps")
        if isinstance(caps, dict):
            cap_entry = caps.pop(tool_id, None) if tool_id else None
            if cap_entry is None:
                cap_entry = caps.pop(key, None)
            if isinstance(cap_entry, dict) and (ts - float(cap_entry.get("ts", 0.0))) <= 60.0:
                effective_end = min(effective_end, max(int(start_line), int(cap_entry.get("end_line", effective_end))))
            conv["pending_caps"] = caps

        entry = files.get(key)
        if not isinstance(entry, dict) or entry.get("mtime_ns") != st.st_mtime_ns or entry.get("size") != st.st_size:
            entry = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "ranges": []}

        ranges = list(entry.get("ranges") or [])
        ranges.append([int(start_line), int(effective_end), int(step_idx), round(ts, 2)])
        entry["ranges"] = ranges[-12:]
        entry["updated_ts"] = ts
        files[key] = entry

        if len(files) > 40:
            ordered_f = sorted(files.items(), key=lambda kv: float((kv[1] or {}).get("updated_ts", 0.0)), reverse=True)
            files = dict(ordered_f[:30])

        conv["files"] = files
        conv["updated_ts"] = ts
        _write_conv_entry(data_dir, "read_cache", conv_id, conv)


def invalidate_cached_read(data_dir: Path, conv_id: str, target_path: Path) -> None:
    if not conv_id:
        return
    with _conv_lock(data_dir, "read_cache", conv_id):
        conv = _read_conv_entry(data_dir, "read_cache", READ_CACHE_FILENAME, conv_id)
        files = conv.get("files")
        if not isinstance(files, dict):
            return
        key = _norm_path_key(target_path)
        if key in files:
            files.pop(key, None)
            conv["files"] = files
            conv["updated_ts"] = time.time()
            _write_conv_entry(data_dir, "read_cache", conv_id, conv)


def invalidate_all_cached_reads(
    data_dir: Path,
    conv_id: str,
    compaction_step_idx: Optional[int] = None,
) -> int:
    if not conv_id:
        return 0
    with _conv_lock(data_dir, "read_cache", conv_id):
        conv = _read_conv_entry(data_dir, "read_cache", READ_CACHE_FILENAME, conv_id)
        if not conv:
            conv = {}
        if compaction_step_idx is not None and compaction_step_idx > 0:
            if int(conv.get("compaction_invalidated_step", 0)) >= compaction_step_idx:
                return 0
            conv["compaction_invalidated_step"] = int(compaction_step_idx)
        files = conv.get("files")
        cleared = len(files) if isinstance(files, dict) else 0
        conv["files"] = {}
        conv["pending_caps"] = {}
        conv["updated_ts"] = time.time()
        _write_conv_entry(data_dir, "read_cache", conv_id, conv)
        return cleared


def check_duplicate_read(
    data_dir: Path,
    conv_id: str,
    target_path: Path,
    start_line: int,
    end_line: int,
    window_s: float = 600.0,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not conv_id or not target_path.is_file() or _is_binary_file(target_path):
        return None
    try:
        st = target_path.stat()
    except OSError:
        return None
    ts = now if now is not None else time.time()
    conv = _read_conv_entry(data_dir, "read_cache", READ_CACHE_FILENAME, conv_id)
    files = conv.get("files")
    if not isinstance(files, dict):
        return None
    entry = files.get(_norm_path_key(target_path))
    if not isinstance(entry, dict):
        return None
    if entry.get("mtime_ns") != st.st_mtime_ns or entry.get("size") != st.st_size:
        return None

    for item in reversed(entry.get("ranges") or []):
        if not isinstance(item, list) or len(item) < 4:
            continue
        ps, pe, prev_step, prev_ts = int(item[0]), int(item[1]), int(item[2]), float(item[3])
        if window_s > 0 and (ts - prev_ts) > window_s:
            continue
        if ps <= start_line and pe >= end_line:
            if end_line >= _FULL_FILE_END_LINE:
                est_tokens = max(50, st.st_size // 4)
            else:
                span_lines = max(1, end_line - start_line + 1)
                est_tokens = min(max(50, st.st_size // 4), span_lines * 14)
            return {
                "prev_step": prev_step,
                "prev_range": (ps, pe),
                "est_tokens": est_tokens,
                "size_bytes": st.st_size,
            }
    return None


def reset_task_budget_if_new_turn(
    data_dir: Path,
    conv_id: str,
    prompt_text: str,
    session_total_fresh: int = 0,
    goal_mode: bool = False,
    now: Optional[float] = None,
) -> None:
    if not conv_id:
        return
    ts = now if now is not None else time.time()
    prompt_hash = hashlib.sha1((prompt_text or "").strip().encode("utf-8")).hexdigest()[:12]
    with _conv_lock(data_dir, "task_budget", conv_id):
        entry = _read_conv_entry(data_dir, "task_budget", TASK_BUDGET_FILENAME, conv_id)
        is_new_turn = (
            not entry
            or bool(entry.get("turn_closed", False))
            or (bool(prompt_text.strip()) and entry.get("prompt_hash") != prompt_hash)
        )
        if not is_new_turn:
            if goal_mode and not entry.get("goal_mode"):
                entry["goal_mode"] = True
                entry["updated_ts"] = ts
                _write_conv_entry(data_dir, "task_budget", conv_id, entry)
            return

        new_entry = {
            "prompt_hash": prompt_hash,
            "tool_calls": 0,
            "turn_start_fresh": int(session_total_fresh) if int(session_total_fresh) > 0 else -1,
            "asked_tool_at": 0,
            "asked_fresh_at": 0,
            "goal_mode": bool(goal_mode),
            "turn_closed": False,
            "updated_ts": ts,
        }
        _write_conv_entry(data_dir, "task_budget", conv_id, new_entry)


def mark_task_turn_closed(data_dir: Path, conv_id: str, now: Optional[float] = None) -> None:
    if not conv_id:
        return
    with _conv_lock(data_dir, "task_budget", conv_id):
        entry = _read_conv_entry(data_dir, "task_budget", TASK_BUDGET_FILENAME, conv_id)
        if not entry:
            return
        entry["turn_closed"] = True
        entry["updated_ts"] = now if now is not None else time.time()
        _write_conv_entry(data_dir, "task_budget", conv_id, entry)


def check_and_increment_task_budget(
    data_dir: Path,
    conv_id: str,
    max_tool_calls: int = 25,
    max_fresh_tokens: int = 180_000,
    current_total_fresh: int = 0,
    goal_mode: bool = False,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not conv_id:
        return None
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "task_budget", conv_id):
        entry = _read_conv_entry(data_dir, "task_budget", TASK_BUDGET_FILENAME, conv_id)
        if not entry or entry.get("turn_closed"):
            entry = {
                "prompt_hash": "",
                "tool_calls": 0,
                "turn_start_fresh": max(0, int(current_total_fresh)),
                "asked_tool_at": 0,
                "asked_fresh_at": 0,
                "goal_mode": bool(goal_mode),
                "turn_closed": False,
                "updated_ts": ts,
            }
        elif goal_mode:
            entry["goal_mode"] = True

        tool_calls = int(entry.get("tool_calls", 0)) + 1
        entry["tool_calls"] = tool_calls
        entry["updated_ts"] = ts

        start_fresh = int(entry.get("turn_start_fresh", -1))
        if current_total_fresh > 0 and (start_fresh < 0 or (start_fresh == 0 and tool_calls == 1)):
            start_fresh = int(current_total_fresh)
            entry["turn_start_fresh"] = start_fresh
        turn_fresh = max(0, int(current_total_fresh) - start_fresh) if (current_total_fresh > 0 and start_fresh >= 0) else 0

        hit: Optional[Dict[str, Any]] = None
        if not bool(entry.get("goal_mode", False)):
            asked_tool_at = int(entry.get("asked_tool_at", 0))
            if max_tool_calls > 0 and tool_calls > max_tool_calls and (asked_tool_at == 0 or tool_calls >= asked_tool_at + 10):
                entry["asked_tool_at"] = tool_calls
                hit = {
                    "reason_kind": "TOOL_CALLS",
                    "tool_calls": tool_calls,
                    "limit": max_tool_calls,
                    "turn_fresh": turn_fresh,
                }
            else:
                asked_fresh_at = int(entry.get("asked_fresh_at", 0))
                fresh_step = max(50_000, max_fresh_tokens // 2) if max_fresh_tokens > 0 else 50_000
                if (
                    max_fresh_tokens > 0
                    and turn_fresh >= max_fresh_tokens
                    and (asked_fresh_at == 0 or turn_fresh >= asked_fresh_at + fresh_step)
                ):
                    entry["asked_fresh_at"] = turn_fresh
                    hit = {
                        "reason_kind": "FRESH_TOKENS",
                        "tool_calls": tool_calls,
                        "limit": max_fresh_tokens,
                        "turn_fresh": turn_fresh,
                    }

        _write_conv_entry(data_dir, "task_budget", conv_id, entry)
        return hit


def record_code_edit(data_dir: Path, conv_id: str, target_path: Path, now: Optional[float] = None) -> None:
    if not conv_id or target_path.suffix.lower() not in _CODE_EXTENSIONS:
        return
    ts = now if now is not None else time.time()
    with _conv_lock(data_dir, "verify_state", conv_id):
        entry = _read_conv_entry(data_dir, "verify_state", VERIFY_STATE_FILENAME, conv_id)
        files = list(entry.get("files") or [])
        name = target_path.name
        if name not in files:
            files.append(name)
        entry["files"] = files[-12:]
        entry["verified"] = False
        entry["updated_ts"] = ts
        _write_conv_entry(data_dir, "verify_state", conv_id, entry)


def record_verify_pass(data_dir: Path, conv_id: str, now: Optional[float] = None) -> None:
    if not conv_id:
        return
    with _conv_lock(data_dir, "verify_state", conv_id):
        entry = _read_conv_entry(data_dir, "verify_state", VERIFY_STATE_FILENAME, conv_id)
        if not entry:
            return
        entry["verified"] = True
        entry["files"] = []
        entry["updated_ts"] = now if now is not None else time.time()
        _write_conv_entry(data_dir, "verify_state", conv_id, entry)


def consume_unverified_edits(data_dir: Path, conv_id: str, clear: bool = True) -> List[str]:
    if not conv_id:
        return []
    with _conv_lock(data_dir, "verify_state", conv_id):
        entry = _read_conv_entry(data_dir, "verify_state", VERIFY_STATE_FILENAME, conv_id)
        if not entry:
            return []
        files = list(entry.get("files") or [])
        verified = bool(entry.get("verified", False))
        if clear:
            _write_conv_entry(data_dir, "verify_state", conv_id, {"files": [], "verified": True, "updated_ts": time.time()})
        return [] if verified else files


def default_plugin_data_dir() -> Path:
    return default_antigravity_dir() / "plugin_data" / "kv-cache-hud"


def _is_unexpanded_env_token(raw: str) -> bool:
    val = raw.strip()
    if not val:
        return True
    if (val.startswith("%") and val.endswith("%") and len(val) > 2) or (
        val.startswith("${") and val.endswith("}") and len(val) > 3
    ):
        return True
    return False


def resolve_data_dir(explicit: Optional[Path] = None) -> Path:
    if explicit is not None:
        raw_exp = str(explicit).strip()
        if not _is_unexpanded_env_token(raw_exp):
            return Path(raw_exp)
    for env_key in ("KV_CACHE_HUD_DATA_DIR", "PLUGIN_DATA", "HUD_FILTER_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw and not _is_unexpanded_env_token(raw):
            return Path(raw)
    return default_plugin_data_dir()


def append_hook_event(data_dir: Path, event: Dict[str, Any]) -> None:
    path = data_dir / EVENTS_FILENAME
    lock_path = data_dir / f"{EVENTS_FILENAME}.lock"
    payload = dict(event)
    payload.setdefault("ts", time.time())
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _file_lock(lock_path, timeout_s=0.5):
        for attempt in range(5):
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                return
            except OSError:
                if attempt < 4:
                    time.sleep(0.005 + random.uniform(0.0, 0.010))
                    continue


def write_hud_snapshot(data_dir: Path, snapshot: Dict[str, Any]) -> None:
    _write_json_atomic(data_dir / SNAPSHOT_FILENAME, snapshot)


def read_hud_snapshot(data_dir: Path, max_age_s: float = 15.0) -> Optional[Dict[str, Any]]:
    path = data_dir / SNAPSHOT_FILENAME
    if not path.is_file():
        return None
    raw = _read_json_dict(path)
    if not raw:
        return None
    try:
        ts = float(raw.get("ts", 0.0))
        if max_age_s > 0 and ts > 0 and (time.time() - ts) > max_age_s:
            return None
        return raw
    except ValueError:
        return None


class HookEventTailer:
    """Incrementally tails hook_events.jsonl and tracks per-session live hook signals."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.events_path = data_dir / EVENTS_FILENAME
        self._offset = 0
        self._initialized = False
        self.active_tools_by_sid: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.last_tool_end_by_sid: Dict[str, float] = {}
        self.bloat_shield_events: List[Dict[str, Any]] = []
        self.cold_cache_blocks: List[Dict[str, Any]] = []
        self.pre_swarm_blocks: List[Dict[str, Any]] = []
        self.doom_loop_breaks: List[Dict[str, Any]] = []
        self.dup_read_blocks: List[Dict[str, Any]] = []
        self.spend_cap_hits: List[Dict[str, Any]] = []
        self.cmd_diet_events: List[Dict[str, Any]] = []
        self.unverified_edit_stops: List[Dict[str, Any]] = []
        self.dup_read_saved_tokens: int = 0
        self.cmd_diet_saved_tokens: int = 0
        self.workspace_by_sid: Dict[str, str] = {}
        self.last_active_conv_id: str = ""
        self.last_active_conv_ts: float = 0.0

    def poll(self, now: float) -> List[Dict[str, Any]]:
        if not self.events_path.is_file():
            self._offset = 0
            self._initialized = True
            return []
        try:
            size = self.events_path.stat().st_size
        except OSError:
            return []

        if not self._initialized:
            self._offset = size
            self._initialized = True
            self._seed_existing_events(now, size)
            self._expire_stale_tools(now)
            return []

        if size < self._offset:
            self._offset = 0
        if size == self._offset:
            self._expire_stale_tools(now)
            return []

        events: List[Dict[str, Any]] = []
        try:
            with self.events_path.open("rb") as fh:
                fh.seek(self._offset)
                chunk = fh.read()
                if not chunk:
                    return []
                last_nl = chunk.rfind(b"\n")
                if last_nl < 0:
                    return []
                complete = chunk[: last_nl + 1]
                self._offset += len(complete)
            for line in complete.decode("utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    if isinstance(ev, dict):
                        events.append(ev)
                except json.JSONDecodeError:
                    continue
        except OSError:
            return []

        for ev in events:
            self._apply_event(ev, now)

        self._expire_stale_tools(now)
        self._trim_file_if_large(size)
        return events

    def _apply_event(self, ev: Dict[str, Any], now: float) -> None:
        kind = str(ev.get("kind") or "")
        sid = str(ev.get("conversation_id") or "")
        ts = float(ev.get("ts") or now)

        if sid:
            self.last_active_conv_id = sid
            self.last_active_conv_ts = ts
            ws_raw = str(ev.get("workspace_path") or "").strip().replace("\\", "/").rstrip("/")
            if ws_raw:
                self.workspace_by_sid[sid] = ws_raw

        if kind == "tool_start" and sid:
            tid = str(ev.get("tool_id") or ev.get("tool_name") or f"t_{ts}")
            tname = str(ev.get("tool_name") or "tool")
            self.active_tools_by_sid.setdefault(sid, {})[tid] = {
                "name": tname,
                "ts": ts,
            }
        elif kind == "tool_end" and sid:
            tid = str(ev.get("tool_id") or "")
            tname = str(ev.get("tool_name") or "")
            bucket = self.active_tools_by_sid.get(sid)
            if bucket:
                if tid and tid in bucket:
                    bucket.pop(tid, None)
                elif tname:
                    for k, v in list(bucket.items()):
                        if v.get("name") == tname:
                            bucket.pop(k, None)
                            break
                if not bucket:
                    self.active_tools_by_sid.pop(sid, None)
            self.last_tool_end_by_sid[sid] = ts
        elif kind == "turn_stop" and sid:
            self.active_tools_by_sid.pop(sid, None)
        elif kind == "bloat_shield":
            self.bloat_shield_events.append(ev)
            if len(self.bloat_shield_events) > 40:
                self.bloat_shield_events = self.bloat_shield_events[-40:]
        elif kind == "cold_cache_guard":
            self.cold_cache_blocks.append(ev)
            if len(self.cold_cache_blocks) > 40:
                self.cold_cache_blocks = self.cold_cache_blocks[-40:]
        elif kind == "pre_swarm_hygiene":
            self.pre_swarm_blocks.append(ev)
            if len(self.pre_swarm_blocks) > 40:
                self.pre_swarm_blocks = self.pre_swarm_blocks[-40:]
        elif kind == "doom_loop_break":
            self.doom_loop_breaks.append(ev)
            if len(self.doom_loop_breaks) > 40:
                self.doom_loop_breaks = self.doom_loop_breaks[-40:]
        elif kind == "dup_read_block":
            self.dup_read_blocks.append(ev)
            self.dup_read_saved_tokens += max(0, int(ev.get("est_tokens", 0)))
            if len(self.dup_read_blocks) > 40:
                self.dup_read_blocks = self.dup_read_blocks[-40:]
        elif kind == "spend_cap_hit":
            self.spend_cap_hits.append(ev)
            if len(self.spend_cap_hits) > 40:
                self.spend_cap_hits = self.spend_cap_hits[-40:]
        elif kind == "cmd_diet":
            self.cmd_diet_events.append(ev)
            self.cmd_diet_saved_tokens += max(0, int(ev.get("saved_tokens", 0)))
            if len(self.cmd_diet_events) > 40:
                self.cmd_diet_events = self.cmd_diet_events[-40:]
        elif kind == "unverified_edit_stop":
            self.unverified_edit_stops.append(ev)
            if len(self.unverified_edit_stops) > 40:
                self.unverified_edit_stops = self.unverified_edit_stops[-40:]

    def _expire_stale_tools(self, now: float, max_age_s: float = 300.0) -> None:
        for sid, bucket in list(self.active_tools_by_sid.items()):
            for tid, info in list(bucket.items()):
                if (now - float(info.get("ts", 0.0))) > max_age_s:
                    bucket.pop(tid, None)
            if not bucket:
                self.active_tools_by_sid.pop(sid, None)

    def _seed_existing_events(self, now: float, file_size: int) -> None:
        seek_pos = max(0, file_size - (MAX_EVENTS_BYTES * 2))
        try:
            with self.events_path.open("rb") as fh:
                if seek_pos > 0:
                    fh.seek(seek_pos)
                    fh.readline()
                chunk = fh.read()
        except OSError:
            return
        for line in chunk.decode("utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                if isinstance(ev, dict):
                    self._apply_event(ev, now)
            except json.JSONDecodeError:
                continue

    def _trim_file_if_large(self, current_size: int) -> None:
        if current_size < MAX_EVENTS_BYTES:
            return
        lock_path = self.data_dir / f"{EVENTS_FILENAME}.lock"
        tmp = self.events_path.with_name(f"{self.events_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        with _file_lock(lock_path, timeout_s=0.5):
            try:
                lines = self.events_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                kept = "\n".join(lines[-100:]) + ("\n" if lines else "")
                tmp.write_text(kept, encoding="utf-8")
                for attempt in range(5):
                    try:
                        os.replace(tmp, self.events_path)
                        self._offset = self.events_path.stat().st_size
                        return
                    except OSError:
                        if attempt < 4:
                            time.sleep(0.015 * (attempt + 1))
            except OSError:
                pass
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

    def signals_for_session(self, sid: str) -> Dict[str, Any]:
        bucket = self.active_tools_by_sid.get(sid) or {}
        tools = [str(v.get("name", "")) for v in bucket.values() if v.get("name")]
        return {
            "active_hook_tools": tools,
            "last_tool_end_ts": float(self.last_tool_end_by_sid.get(sid, 0.0)),
        }
