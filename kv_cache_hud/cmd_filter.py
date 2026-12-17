from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .hook_ipc import append_hook_event, resolve_data_dir

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")

_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
DEFAULT_CMD_TIMEOUT_S = 180.0
DEFAULT_MAX_CAPTURE_BYTES = 8 * 1024 * 1024  # 8 MiB

_NOISY_CMD_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py)\s+-m\s+(?:pytest|unittest)\b", re.IGNORECASE),
    re.compile(r"^pytest\b", re.IGNORECASE),
    re.compile(r"^(?:npm|pnpm|yarn)\s+(?:test|run\s+(?:test|build|lint|typecheck|check))\b", re.IGNORECASE),
    re.compile(r"^(?:npx\s+)?(?:tsc|vitest|jest|eslint)\b", re.IGNORECASE),
    re.compile(r"^cargo\s+(?:build|test|check|clippy)\b", re.IGNORECASE),
    re.compile(r"^(?:pio|platformio)\s+(?:run|test|check)\b", re.IGNORECASE),
    re.compile(r"^idf\.py\s+(?:build|flash|size)\b", re.IGNORECASE),
    re.compile(r"^go\s+(?:test|build|vet)\b", re.IGNORECASE),
    re.compile(r"^(?:cmake\s+--build|ninja|make)\b", re.IGNORECASE),
)

_PRIORITY_LINE_RE = re.compile(
    r"(?:\b(?:ERROR|FAILED|FAIL|FATAL|Traceback|AssertionError|TypeError|ValueError|SyntaxError|"
    r"ImportError|ModuleNotFoundError|RuntimeError|KeyError|AttributeError|IndexError|OSError|"
    r"Exception|panic:|undefined reference)\b|"
    r"error\[E\d+\]|error\s+TS\d+|^\s*E\s+|^\s*={3,}\s*(?:FAILURES|ERRORS|short test summary)|"
    r"^\s*-->\s+[^\s]+:\d+:\d+|^[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+:\d+(?::\d+)?:\s*(?:error|fatal|undefined|cannot))",
    re.IGNORECASE,
)

_TRACEBACK_START_RE = re.compile(r"^\s*Traceback \(most recent call last\):", re.IGNORECASE)
_TRACEBACK_CHAIN_RE = re.compile(
    r"^\s*(?:During handling of the above exception|The above exception was the direct cause)",
    re.IGNORECASE,
)
_DIAG_CONT_RE = re.compile(
    r"^(?:\s+(?:File\s+\"|at\s+|\^+|~+|\||-->|help:|note:|E\s+|>|\d+\s*\|)|"
    r"\s*\d+\s*\||-->\s+|note:|help:|In file included from|required from)",
    re.IGNORECASE,
)
_PY_EXC_END_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt|Warning)(?::.*)?$")

_WARNING_LINE_RE = re.compile(r"(?:\bwarning\b|warn\b|deprecated)", re.IGNORECASE)
_DIGITS_AND_PATHS_RE = re.compile(r"\d+")


def _ps_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _sanitize_conv_id(conv_id: str) -> str:
    cleaned = (conv_id or "").strip()
    if not cleaned:
        return ""
    if _SAFE_CONV_ID_RE.match(cleaned):
        return cleaned
    return re.sub(r"[^A-Za-z0-9._:@/-]", "", cleaned)[:128]


def _redact_for_log(raw_text: str) -> str:
    try:
        from .preflight_filter import mask_secrets

        masked, _ = mask_secrets(raw_text)
        return masked
    except Exception:
        return raw_text


def is_noisy_command(cmd: str) -> bool:
    stripped = (cmd or "").strip()
    if not stripped:
        return False
    # Never wrap compound shell expressions, redirections, variable expansions, or self-calls.
    if any(tok in stripped for tok in ("|", ">", "<", ";", "&&", "||", "\n", "$(", "`")):
        return False
    if "kv_cache_hud.cmd_filter" in stripped:
        return False
    return any(pat.match(stripped) for pat in _NOISY_CMD_PATTERNS)


def strip_ansi_and_progress(raw: str) -> str:
    if not raw:
        return ""
    text = _ANSI_OSC_RE.sub("", raw)
    text = _ANSI_CSI_RE.sub("", text)
    text = _ANSI_OTHER_RE.sub("", text)
    text = text.replace("\r\n", "\n")

    cleaned_lines: List[str] = []
    for raw_line in text.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p.strip()]
            raw_line = parts[-1] if parts else ""
        cleaned_lines.append(raw_line.rstrip())
    return "\n".join(cleaned_lines)


def _collapse_repeated_lines(lines: List[str]) -> Tuple[List[str], int]:
    out: List[str] = []
    collapsed = 0
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        norm = _DIGITS_AND_PATHS_RE.sub("#", line.strip())
        if not norm:
            if out and out[-1] == "":
                collapsed += 1
            else:
                out.append("")
            idx += 1
            continue

        run_end = idx + 1
        while run_end < n:
            next_norm = _DIGITS_AND_PATHS_RE.sub("#", lines[run_end].strip())
            if next_norm == norm and (lines[run_end] == line or _WARNING_LINE_RE.search(line)):
                run_end += 1
            else:
                break

        run_len = run_end - idx
        out.append(line)
        if run_len >= 3:
            skipped = run_len - 1
            collapsed += skipped
            out.append(f"... [KenShield collapsed x{skipped} similar lines]")
        elif run_len == 2:
            out.append(lines[idx + 1])
        idx = run_end
    return out, collapsed


def _extract_diagnostic_blocks(lines: List[str], start: int, end: int) -> List[Tuple[int, int]]:
    """Return contiguous (lo, hi) inclusive line ranges covering full tracebacks and compiler diagnostics."""
    blocks: List[Tuple[int, int]] = []
    i = start
    while i < end:
        line = lines[i]
        if _TRACEBACK_START_RE.match(line):
            lo = i
            j = i + 1
            while j < end:
                ln = lines[j]
                if not ln.strip():
                    if j + 1 < end and _TRACEBACK_CHAIN_RE.match(lines[j + 1]):
                        j += 1
                        continue
                    break
                if ln.startswith((" ", "\t")) or _TRACEBACK_CHAIN_RE.match(ln) or _TRACEBACK_START_RE.match(ln):
                    j += 1
                    continue
                # Include the terminal exception line itself.
                j += 1
                if j < end and _TRACEBACK_CHAIN_RE.match(lines[j]):
                    continue
                break
            blocks.append((lo, min(end - 1, j - 1)))
            i = max(i + 1, j)
            continue

        if _PRIORITY_LINE_RE.search(line):
            lo = max(start, i - 1)
            j = i + 1
            while j < end and (j - lo) < 28:
                ln = lines[j]
                if not ln.strip():
                    break
                if _DIAG_CONT_RE.match(ln) or _PRIORITY_LINE_RE.search(ln) or _PY_EXC_END_RE.match(ln.strip()):
                    j += 1
                    continue
                if ln.startswith(("  ", "\t")):
                    j += 1
                    continue
                break
            hi = min(end - 1, max(i + 1, j - 1))
            blocks.append((lo, hi))
            i = max(i + 1, hi + 1)
            continue
        i += 1

    if not blocks:
        return []
    merged: List[Tuple[int, int]] = [blocks[0]]
    for lo, hi in blocks[1:]:
        p_lo, p_hi = merged[-1]
        if lo <= p_hi + 2:
            merged[-1] = (p_lo, max(p_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _select_priority_indices(lines: List[str], start: int, end: int, budget: int) -> List[int]:
    blocks = _extract_diagnostic_blocks(lines, start, end)
    if not blocks:
        return []
    all_count = sum(hi - lo + 1 for lo, hi in blocks)
    if all_count <= budget:
        return [idx for lo, hi in blocks for idx in range(lo, hi + 1)]

    # Keep full first and last diagnostic blocks first, then fill middle blocks without truncating stack tails.
    chosen_blocks: List[Tuple[int, int]] = []
    remaining = budget
    order = [0]
    if len(blocks) > 1:
        order.append(len(blocks) - 1)
    order.extend(range(1, len(blocks) - 1))

    for bi in order:
        if remaining <= 0:
            break
        lo, hi = blocks[bi]
        length = hi - lo + 1
        if length <= remaining:
            chosen_blocks.append((lo, hi))
            remaining -= length
        elif remaining >= 6:
            # Preserve head + tail of an oversized traceback so root exception line stays visible.
            head_n = remaining // 3
            tail_n = remaining - head_n
            chosen_blocks.append((lo, lo + head_n - 1))
            chosen_blocks.append((hi - tail_n + 1, hi))
            remaining = 0

    chosen_set: set[int] = set()
    for lo, hi in chosen_blocks:
        chosen_set.update(range(lo, hi + 1))
    return sorted(chosen_set)


def _persist_redacted_log(raw_text: str, log_path: Optional[Path]) -> str:
    if log_path is None:
        return ""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(_redact_for_log(raw_text), encoding="utf-8", errors="replace")
        _prune_old_logs(log_path.parent, keep=30)
        return str(log_path)
    except OSError:
        return ""


def compress_command_output(
    raw_text: str,
    max_lines: int = 120,
    log_path: Optional[Path] = None,
) -> Dict[str, Any]:
    max_lines = max(30, int(max_lines))
    orig_lines = raw_text.splitlines() if raw_text else []
    cleaned = strip_ansi_and_progress(raw_text)
    cleaned_lines = cleaned.splitlines()
    dedup_lines, collapsed_count = _collapse_repeated_lines(cleaned_lines)

    orig_tokens = max(0, len(raw_text) // 4)
    if len(dedup_lines) <= max_lines:
        saved_log_str = _persist_redacted_log(raw_text, log_path) if collapsed_count > 0 else ""
        body = "\n".join(dedup_lines)
        if saved_log_str:
            body = f"{body}\n[KenShield Output Diet] Full log: {saved_log_str}"
        kept_tokens = max(0, len(body) // 4)
        saved_tokens = max(0, orig_tokens - kept_tokens)
        return {
            "text": body,
            "compressed": saved_tokens >= 100 or collapsed_count >= 5,
            "orig_lines": len(orig_lines),
            "kept_lines": len(dedup_lines),
            "orig_tokens": orig_tokens,
            "kept_tokens": kept_tokens,
            "saved_tokens": saved_tokens,
            "log_path": saved_log_str,
        }

    head_quota = max(12, max_lines // 5)
    tail_quota = max(20, max_lines // 3)
    mid_quota = max(16, max_lines - head_quota - tail_quota - 3)

    total = len(dedup_lines)
    head_indices = set(range(0, min(head_quota, total)))
    tail_start = max(head_quota, total - tail_quota)
    tail_indices = set(range(tail_start, total))

    priority_indices = _select_priority_indices(dedup_lines, head_quota, tail_start, mid_quota)

    kept: List[str] = [dedup_lines[i] for i in sorted(head_indices)]
    omitted_mid = (tail_start - head_quota) - len(priority_indices)
    if priority_indices:
        if priority_indices[0] > head_quota:
            kept.append(f"... [KenShield omitted {priority_indices[0] - head_quota} non-error lines] ...")
        prev_i = priority_indices[0] - 1
        for i in priority_indices:
            if i > prev_i + 1:
                kept.append(f"... [omitted {i - prev_i - 1} lines] ...")
            kept.append(dedup_lines[i])
            prev_i = i
        if prev_i + 1 < tail_start:
            kept.append(f"... [omitted {tail_start - prev_i - 1} lines] ...")
    elif omitted_mid > 0:
        kept.append(f"... [KenShield omitted {omitted_mid} middle lines] ...")

    kept.extend(dedup_lines[i] for i in sorted(tail_indices))

    saved_log_str = _persist_redacted_log(raw_text, log_path)

    body = "\n".join(kept)
    kept_tokens = max(0, len(body) // 4)
    saved_tokens = max(0, orig_tokens - kept_tokens)
    footer = (
        f"\n[KenShield Output Diet] Nén {len(orig_lines)} -> {len(kept)} dòng "
        f"(tiết kiệm ~{saved_tokens:,} tok)"
        + (f" · Full log: {saved_log_str}" if saved_log_str else "")
    )
    final_text = body + footer
    return {
        "text": final_text,
        "compressed": True,
        "orig_lines": len(orig_lines),
        "kept_lines": len(kept),
        "orig_tokens": orig_tokens,
        "kept_tokens": max(0, len(final_text) // 4),
        "saved_tokens": max(0, orig_tokens - max(0, len(final_text) // 4)),
        "log_path": saved_log_str,
    }


def _prune_old_logs(logs_dir: Path, keep: int = 30) -> None:
    try:
        files = sorted(logs_dir.glob("cmd_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def build_wrapped_command(
    original_cmd: str,
    py_exe: str,
    max_lines: int = 120,
    data_dir: Optional[Path] = None,
    conv_id: str = "",
) -> str:
    # Base64 avoids quoting/escaping hazards for the wrapped command across PowerShell and POSIX shells.
    encoded = base64.b64encode(original_cmd.encode("utf-8")).decode("ascii")
    src_root = str(Path(__file__).resolve().parent.parent)
    safe_conv = _sanitize_conv_id(conv_id)

    if os.name == "nt":
        parts = [
            f"& {_ps_quote(py_exe)}",
            "-m",
            "kv_cache_hud.cmd_filter",
            "--max-lines",
            str(max(30, int(max_lines))),
            "--cmd-b64",
            encoded,
        ]
        if data_dir is not None:
            parts.extend(["--data-dir", _ps_quote(str(data_dir))])
        if safe_conv:
            parts.extend(["--conv-id", _ps_quote(safe_conv)])
        q_root = _ps_quote(src_root)
        ps_pypath = f"if ($env:PYTHONPATH) {{ {q_root} + ';' + $env:PYTHONPATH }} else {{ {q_root} }}"
        return f"$env:PYTHONPATH = {ps_pypath}; $env:PYTHONUTF8 = '1'; " + " ".join(parts)

    parts = [
        shlex.quote(py_exe),
        "-m",
        "kv_cache_hud.cmd_filter",
        "--max-lines",
        str(max(30, int(max_lines))),
        "--cmd-b64",
        encoded,
    ]
    if data_dir is not None:
        parts.extend(["--data-dir", shlex.quote(str(data_dir))])
    if safe_conv:
        parts.extend(["--conv-id", shlex.quote(safe_conv)])
    return f"PYTHONPATH={shlex.quote(src_root)}:${{PYTHONPATH:-}} PYTHONUTF8=1 " + " ".join(parts)


def run_filtered_command(
    cmd: str,
    max_lines: int = 120,
    data_dir: Optional[Path] = None,
    conv_id: str = "",
    timeout_s: Optional[float] = None,
    max_capture_bytes: int = DEFAULT_MAX_CAPTURE_BYTES,
) -> int:
    resolved_dir = resolve_data_dir(data_dir)
    if timeout_s is None:
        env_to = os.environ.get("KV_CACHE_HUD_CMD_TIMEOUT", "").strip()
        try:
            timeout_s = float(env_to) if env_to else DEFAULT_CMD_TIMEOUT_S
        except ValueError:
            timeout_s = DEFAULT_CMD_TIMEOUT_S
    timeout_s = max(1.0, float(timeout_s))
    max_capture_bytes = max(65_536, int(max_capture_bytes))

    if os.name == "nt":
        ps_cmd = cmd.lstrip()
        if ps_cmd.startswith(('"', "'")):
            ps_cmd = "& " + ps_cmd
        ps_script = f"{ps_cmd}; if ($null -ne $LASTEXITCODE) {{ exit $LASTEXITCODE }}"
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    else:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    chunks: List[bytes] = []
    captured = 0
    truncated_bytes = 0

    def _reader() -> None:
        nonlocal captured, truncated_bytes
        if proc.stdout is None:
            return
        try:
            while True:
                buf = proc.stdout.read(65536)
                if not buf:
                    break
                if captured < max_capture_bytes:
                    take = min(len(buf), max_capture_bytes - captured)
                    chunks.append(buf[:take])
                    captured += take
                    if take < len(buf):
                        truncated_bytes += len(buf) - take
                else:
                    truncated_bytes += len(buf)
        except OSError:
            pass

    reader_t = threading.Thread(target=_reader, daemon=True)
    reader_t.start()

    timed_out = False
    try:
        returncode = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        returncode = 124
    finally:
        reader_t.join(timeout=2.0)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    raw = b"".join(chunks).decode("utf-8", errors="replace")
    if truncated_bytes > 0:
        raw += f"\n[KenShield Output Diet] Output exceeded {max_capture_bytes // (1024 * 1024)} MiB cap ({truncated_bytes:,} bytes discarded).\n"
    if timed_out:
        raw += f"\n[KenShield Output Diet] Command timed out after {timeout_s:.1f}s (exit 124).\n"

    digest = hashlib.sha1(f"{time.time()}:{cmd}".encode("utf-8")).hexdigest()[:8]
    log_path = resolved_dir / "cmd_logs" / f"cmd_{int(time.time())}_{digest}.log"
    res = compress_command_output(raw, max_lines=max_lines, log_path=log_path)

    safe_conv = _sanitize_conv_id(conv_id)
    if res["saved_tokens"] > 0 and safe_conv:
        append_hook_event(
            resolved_dir,
            {
                "kind": "cmd_diet",
                "conversation_id": safe_conv,
                "cmd": cmd[:96],
                "orig_lines": res["orig_lines"],
                "kept_lines": res["kept_lines"],
                "saved_tokens": res["saved_tokens"],
                "log_path": res["log_path"],
                "ts": time.time(),
            },
        )

    out_text = res["text"]
    if out_text:
        if not out_text.endswith("\n"):
            out_text += "\n"
        sys.stdout.write(out_text)
        sys.stdout.flush()
    return int(returncode)


def main() -> None:
    parser = argparse.ArgumentParser(description="KenShield Defender Terminal Output Diet Wrapper")
    parser.add_argument("--cmd-b64", type=str, default="")
    parser.add_argument("--cmd", type=str, default="")
    parser.add_argument("--max-lines", type=int, default=120)
    parser.add_argument("--data-dir", type=str, default="")
    parser.add_argument("--conv-id", type=str, default="")
    parser.add_argument("--timeout", type=float, default=None)
    args = parser.parse_args()

    cmd = args.cmd
    if args.cmd_b64:
        cmd = base64.b64decode(args.cmd_b64.encode("ascii")).decode("utf-8")
    if not cmd.strip():
        sys.exit(0)
    data_dir = Path(args.data_dir) if args.data_dir else None
    code = run_filtered_command(
        cmd,
        max_lines=args.max_lines,
        data_dir=data_dir,
        conv_id=args.conv_id,
        timeout_s=args.timeout,
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
