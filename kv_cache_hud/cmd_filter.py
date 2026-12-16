from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .hook_ipc import append_hook_event, resolve_data_dir

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")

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
    r"ImportError|ModuleNotFoundError|Exception|panic:|undefined reference)\b|"
    r"error\[E\d+\]|error\s+TS\d+|^\s*E\s+|^\s*={3,}\s*(?:FAILURES|ERRORS|short test summary))",
    re.IGNORECASE,
)

_WARNING_LINE_RE = re.compile(r"(?:\bwarning\b|warn\b|deprecated)", re.IGNORECASE)
_DIGITS_AND_PATHS_RE = re.compile(r"\d+")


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
        body = "\n".join(dedup_lines)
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
            "log_path": "",
        }

    head_quota = max(12, max_lines // 5)
    tail_quota = max(20, max_lines // 3)
    mid_quota = max(10, max_lines - head_quota - tail_quota - 3)

    total = len(dedup_lines)
    head_indices = set(range(0, min(head_quota, total)))
    tail_start = max(head_quota, total - tail_quota)
    tail_indices = set(range(tail_start, total))

    priority_indices: List[int] = []
    for i in range(head_quota, tail_start):
        if _PRIORITY_LINE_RE.search(dedup_lines[i]):
            for ctx_i in (i - 1, i, i + 1):
                if head_quota <= ctx_i < tail_start and ctx_i not in priority_indices:
                    priority_indices.append(ctx_i)
            if len(priority_indices) >= mid_quota:
                break
    priority_indices = sorted(priority_indices[:mid_quota])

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

    saved_log_str = ""
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(raw_text, encoding="utf-8", errors="replace")
            saved_log_str = str(log_path)
            _prune_old_logs(log_path.parent, keep=30)
        except OSError:
            saved_log_str = ""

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
    # Base64 avoids quoting/escaping hazards across PowerShell and cmd.exe.
    import base64

    encoded = base64.b64encode(original_cmd.encode("utf-8")).decode("ascii")
    src_root = str(Path(__file__).resolve().parent.parent)
    parts = [
        f'"{py_exe}"' if os.name != "nt" else f'& "{py_exe}"',
        "-m",
        "kv_cache_hud.cmd_filter",
        "--max-lines",
        str(max(30, int(max_lines))),
        "--src-root",
        f'"{src_root}"',
        "--cmd-b64",
        encoded,
    ]
    if data_dir is not None:
        parts.extend(["--data-dir", f'"{data_dir}"'])
    if conv_id:
        parts.extend(["--conv-id", conv_id])
    if os.name == "nt":
        ps_pypath = f'if ($env:PYTHONPATH) {{ "{src_root};$env:PYTHONPATH" }} else {{ "{src_root}" }}'
        return f'$env:PYTHONPATH = {ps_pypath}; $env:PYTHONUTF8="1"; ' + " ".join(parts)
    return f'PYTHONPATH="{src_root}:${{PYTHONPATH:-}}" PYTHONUTF8=1 ' + " ".join(parts)


def run_filtered_command(
    cmd: str,
    max_lines: int = 120,
    data_dir: Optional[Path] = None,
    conv_id: str = "",
) -> int:
    resolved_dir = resolve_data_dir(data_dir)
    if os.name == "nt":
        # Execute via Windows PowerShell so single-quoted args and PS syntax match Antigravity's shell.
        ps_cmd = cmd.lstrip()
        if ps_cmd.startswith('"'):
            ps_cmd = "& " + ps_cmd
        ps_script = f"{ps_cmd}; if ($null -ne $LASTEXITCODE) {{ exit $LASTEXITCODE }}"
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    else:
        proc = subprocess.run(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    raw = proc.stdout or ""
    digest = hashlib.sha1(f"{time.time()}:{cmd}".encode("utf-8")).hexdigest()[:8]
    log_path = resolved_dir / "cmd_logs" / f"cmd_{int(time.time())}_{digest}.log"
    res = compress_command_output(raw, max_lines=max_lines, log_path=log_path)

    if res["saved_tokens"] > 0 and conv_id:
        append_hook_event(
            resolved_dir,
            {
                "kind": "cmd_diet",
                "conversation_id": conv_id,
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
    return int(proc.returncode)


def main() -> None:
    import base64

    parser = argparse.ArgumentParser(description="KenShield Defender Terminal Output Diet Wrapper")
    parser.add_argument("--cmd-b64", type=str, default="")
    parser.add_argument("--cmd", type=str, default="")
    parser.add_argument("--max-lines", type=int, default=120)
    parser.add_argument("--data-dir", type=str, default="")
    parser.add_argument("--conv-id", type=str, default="")
    parser.add_argument("--src-root", type=str, default="")
    args = parser.parse_args()

    cmd = args.cmd
    if args.cmd_b64:
        cmd = base64.b64decode(args.cmd_b64.encode("ascii")).decode("utf-8")
    if not cmd.strip():
        sys.exit(0)
    data_dir = Path(args.data_dir) if args.data_dir else None
    code = run_filtered_command(cmd, max_lines=args.max_lines, data_dir=data_dir, conv_id=args.conv_id)
    sys.exit(code)


if __name__ == "__main__":
    main()
