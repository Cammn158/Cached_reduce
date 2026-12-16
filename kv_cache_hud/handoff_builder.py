from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from .ast_reader import code_outline
from .transcript_watcher import SessionLedger

_RE_TODO_ITEM = re.compile(r"^\s*[-*]\s+\[\s\]\s+(.+)$")
_CODE_EXTS = {".py", ".c", ".h", ".cpp", ".hpp", ".ino", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".cs"}


def _fmt_tok(val: int) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}k"
    return str(val)


def _run_git_probe(ws_dir: Path, args: List[str], timeout: float = 0.8) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(ws_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def collect_workspace_git_snapshot(workspace_path: str) -> Dict[str, object]:
    if not workspace_path:
        return {}
    ws_dir = Path(workspace_path)
    if not ws_dir.is_dir():
        return {}
    branch = _run_git_probe(ws_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    if not branch:
        return {}
    status_raw = _run_git_probe(ws_dir, ["status", "--short"])
    diff_stat = _run_git_probe(ws_dir, ["diff", "--stat", "--no-color"])
    status_lines = [ln.rstrip() for ln in status_raw.splitlines() if ln.strip()][:15]
    diff_lines = [ln.rstrip() for ln in diff_stat.splitlines() if ln.strip()][-12:]
    return {
        "branch": branch,
        "status_lines": status_lines,
        "diff_lines": diff_lines,
    }


def collect_pending_checklist_items(ledger: SessionLedger, limit: int = 8) -> List[str]:
    candidates: List[Path] = []
    brain_dir = ledger.transcript_path.parent
    for _ in range(3):
        if (brain_dir / "task.md").is_file():
            candidates.append(brain_dir / "task.md")
            break
        if brain_dir.parent == brain_dir:
            break
        brain_dir = brain_dir.parent
    if ledger.workspace_path:
        ws = Path(ledger.workspace_path)
        for name in ("task.md", "TODO.md", "PLAN.md"):
            p = ws / name
            if p.is_file() and p not in candidates:
                candidates.append(p)

    todos: List[str] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            m = _RE_TODO_ITEM.match(line)
            if m:
                item = m.group(1).strip()
                if item and item not in todos:
                    todos.append(item[:140])
                    if len(todos) >= limit:
                        return todos
    return todos


def collect_failed_attempts(ledger: SessionLedger, limit: int = 5, max_tail_bytes: int = 131_072) -> List[str]:
    tpath = ledger.transcript_path
    if not tpath.is_file():
        return []
    try:
        size = tpath.stat().st_size
        with tpath.open("rb") as fh:
            if size > max_tail_bytes:
                fh.seek(size - max_tail_bytes)
                fh.readline()
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return []

    failures: List[str] = []
    seen: set[str] = set()
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        status = str(obj.get("status") or "").upper()
        content = str(obj.get("content") or "")
        is_err = status == "ERROR" or "Command exited with code" in content or "AssertionError:" in content or "Traceback (most recent call last):" in content
        if not is_err:
            continue
        if "Command exited with code 0" in content:
            continue
        snippet = ""
        for cln in content.splitlines():
            s = cln.strip()
            if not s or s.startswith(("Created At:", "Completed At:", "Command output:")):
                continue
            if any(k in s for k in ("Error", "error:", "FAILED", "PermissionError", "Exception")):
                snippet = s
                break
        if not snippet:
            for cln in content.splitlines():
                s = cln.strip()
                if s and not s.startswith(("Created At:", "Completed At:", "Command output:")) and "exited with code" in s:
                    snippet = s
                    break
        if not snippet:
            for cln in content.splitlines():
                s = cln.strip()
                if s and not s.startswith(("Created At:", "Completed At:")):
                    snippet = s
                    break
        if not snippet:
            continue
        compact = " ".join(snippet.split())[:150]
        key = compact.lower()[:80]
        if key not in seen:
            seen.add(key)
            failures.append(compact)
            if len(failures) >= limit:
                break
    return list(reversed(failures))


def collect_touched_symbols(
    file_paths: List[str],
    workspace_path: str = "",
    max_files: int = 4,
    max_symbols_per_file: int = 5,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    seen_norm: set[str] = set()
    ws = Path(workspace_path) if workspace_path else None
    for raw in reversed(file_paths):
        p = Path(raw)
        if not p.is_absolute() and ws is not None:
            p = ws / p
        if not p.is_file() or p.suffix.lower() not in _CODE_EXTS:
            continue
        norm = str(p).replace("\\", "/").lower()
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        ol = code_outline(p, max_symbols=max_symbols_per_file * 2)
        if not ol.get("ok") or not ol.get("symbols"):
            continue
        syms = [
            f"`{s['qualified_name']}` (L{s['start_line']}-L{s['end_line']})"
            for s in ol["symbols"][:max_symbols_per_file]
        ]
        results.append({"file": p.name, "path": str(p), "symbols": syms})
        if len(results) >= max_files:
            break
    return results


def build_handoff_prompt(
    ledger: Optional[SessionLedger],
    alias: str = "",
    include_git: bool = True,
    hygiene: Optional[Dict[str, Any]] = None,
) -> str:
    if ledger is None:
        return "# Context Handoff Summary\n\nChưa có phiên nào được chọn."

    title = alias or ledger.title or ledger.session_id
    last_step = ledger.steps[-1] if ledger.steps else None
    ctx = last_step.context_tokens if last_step else 0
    total_prompt = ledger.total_cache_read + ledger.total_fresh_input
    cache_pct = (ledger.total_cache_read / total_prompt * 100.0) if total_prompt > 0 else 0.0

    lines = [
        f"# KenShield Context Handoff v3 — {title}",
        "",
        "## 1. Thông tin Phiên & Quota",
        f"- **Session ID:** `{ledger.session_id}`",
        f"- **Workspace:** `{ledger.workspace_path or ledger.project_name}`",
        f"- **Model:** `{ledger.current_model}`",
        f"- **Ngữ cảnh trước khi cắt phiên:** `{_fmt_tok(ctx)}` tokens (`{len(ledger.steps)}` bước LLM)",
        f"- **Hiệu suất Cache cũ:** `{cache_pct:.1f}%` Cache Read (`{_fmt_tok(ledger.total_cache_read)}`) | Fresh Input (`{_fmt_tok(ledger.total_fresh_input)}`) | Rớt cache: `{ledger.cache_miss_count}` lần",
    ]
    if isinstance(hygiene, dict) and "score" in hygiene:
        lines.append(f"- **Context Hygiene cũ:** `{hygiene['score']}/100 ({hygiene.get('grade', 'CLEAN')})`")

    lines.extend(["", "## 2. Mục tiêu & Yêu cầu Gần nhất"])
    if ledger.first_user_prompt:
        lines.append(f"- **Yêu cầu gốc:** {ledger.first_user_prompt}")
    if ledger.last_user_prompt and ledger.last_user_prompt != ledger.first_user_prompt:
        lines.append(f"- **Yêu cầu gần nhất:** {ledger.last_user_prompt}")
    if not ledger.first_user_prompt and not ledger.last_user_prompt:
        lines.append("- *(Không có tóm tắt yêu cầu đầu vào trong log)*")

    lines.extend(["", "## 3. Tệp, Symbols Trọng tâm & Trạng thái Git"])
    candidate_files: List[str] = list(ledger.recent_files[-8:])
    if candidate_files:
        lines.append("- **Tệp vừa chạm tới:**")
        for fp in candidate_files:
            lines.append(f"  - `{fp}`")
    else:
        lines.append("- *(Chưa ghi nhận đường dẫn tệp trong tool_calls)*")

    git_snap = collect_workspace_git_snapshot(ledger.workspace_path) if include_git else {}
    if git_snap:
        lines.append(f"- **Git Branch:** `{git_snap['branch']}`")
        status_lines = git_snap.get("status_lines") or []
        if status_lines:
            lines.append("- **Git Status (`--short`):**")
            lines.append("```text")
            lines.extend(status_lines)  # type: ignore[arg-type]
            lines.append("```")
            for sl in status_lines:
                parts = str(sl).strip().split(maxsplit=1)
                if len(parts) == 2:
                    candidate_files.append(parts[1].strip())
        diff_lines = git_snap.get("diff_lines") or []
        if diff_lines:
            lines.append("- **Git Diff (`--stat`):**")
            lines.append("```text")
            lines.extend(diff_lines)  # type: ignore[arg-type]
            lines.append("```")

    sym_entries = collect_touched_symbols(candidate_files, workspace_path=ledger.workspace_path)
    if sym_entries:
        lines.append("- **Symbols trọng tâm (dùng `read_symbol` thay vì đọc cả tệp):**")
        for item in sym_entries:
            lines.append(f"  - `{item['file']}`: {', '.join(item['symbols'])}")

    if candidate_files and ledger.workspace_path and Path(ledger.workspace_path).is_dir():
        from .code_graph import query_graph_impact

        impact = query_graph_impact(Path(ledger.workspace_path), candidate_files[-1], max_hops=2, max_items=6)
        if impact.get("ok"):
            deps = [d["file"] for d in (impact.get("dependents") or [])[:4]]
            tests = list(impact.get("related_tests") or [])[:4]
            if deps:
                lines.append(f"- **Tệp chịu ảnh hưởng (1-hop graph):** {', '.join(f'`{d}`' for d in deps)}")
            if tests:
                lines.append(f"- **Tests liên quan cần chạy:** {', '.join(f'`{t}`' for t in tests)}")

    sec_num = 4
    todos = collect_pending_checklist_items(ledger)
    if todos:
        lines.extend(["", f"## {sec_num}. Việc Còn Dở Dang (Checklist)"])
        for item in todos:
            lines.append(f"- [ ] {item}")
        sec_num += 1

    failed_attempts = collect_failed_attempts(ledger)
    if failed_attempts:
        lines.extend(["", f"## {sec_num}. Sổ cái Lỗi Đã Thử (Negative Memory — Tránh lặp lại)"])
        for err in failed_attempts:
            lines.append(f"- ❌ {err}")
        sec_num += 1

    if last_step:
        tools_str = ", ".join(last_step.tool_calls) if last_step.tool_calls else "Trả lời người dùng"
        lines.extend(
            [
                "",
                f"## {sec_num}. Bước Cuối & Chỉ thị Tiếp tục",
                f"- **Bước cuối (`#{last_step.step_index}`):** `{tools_str}`",
                "- Hãy ưu tiên dùng `code_outline` / `read_symbol` trên các tệp trên, tránh lặp lại các lỗi ở mục Negative Memory, rồi tiếp tục phần việc còn dở dang.",
            ]
        )

    return "\n".join(lines).strip() + "\n"
