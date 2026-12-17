from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .customization_scanner import detect_workspace_stack

_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    "out",
    "target",
    ".next",
    ".nuxt",
    ".pio",
    ".cache",
    "coverage",
    ".idea",
    ".vscode",
}

_EXT_LANG = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".ino": "cpp",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".cs": "csharp",
    ".md": "markdown",
}

MAX_AST_READ_BYTES = 2 * 1024 * 1024

_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import\b|from\s+\S+\s+import\b|#include\b|using\b|use\s+\S+|package\b|const\s+\S+\s*=\s*require\()"
)

_C_LIKE_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public|private|protected|internal|static|inline|virtual|extern|async|unsafe|pub(?:\([^)]*\))?|\s)*"
    r"(?:(class|struct|enum|interface|trait|impl|type|namespace)\s+([A-Za-z_]\w*)|"
    r"(?:function|fn|func|def)\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)(?:\s*<[^>]*>)?\s*\(([^)]*)\)|"
    r"(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:\(([^)]*)\)|([A-Za-z_$][\w$]*))\s*=>)"
)

_C_FUNC_RE = re.compile(
    r"^\s*(?:(?:static|inline|extern|virtual|constexpr|const|unsigned|signed|struct|enum)\s+)*"
    r"[A-Za-z_][\w:<>*&\s]{1,48}?\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\(([^;{}]*)\)\s*(?:const\s*)?(?:\{|$)"
)
_C_CONTROL_WORDS = {"if", "for", "while", "switch", "catch", "return", "sizeof", "else", "do"}


def _est_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _scan_brace_tokens(line: str, state: Dict[str, Any]) -> Tuple[int, int, bool]:
    """Stateful scanner handling /* */, //, strings, and JS/TS template literals `${...}`."""
    opens = 0
    closes = 0
    saw_semi = False
    i = 0
    n = len(line)
    in_block = bool(state.get("in_block", False))
    quote = str(state.get("quote", ""))  # "", "'", '"', "`"
    tpl_depths: List[int] = list(state.get("tpl_depths", []))
    brace_depth = int(state.get("brace_depth", 0))

    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            i += 1
            continue

        if quote == "`":
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                quote = ""
                i += 1
                continue
            if ch == "$" and nxt == "{":
                tpl_depths.append(brace_depth)
                brace_depth += 1
                opens += 1
                quote = ""
                i += 2
                continue
            i += 1
            continue

        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue

        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            opens += 1
        elif ch == "}":
            brace_depth -= 1
            closes += 1
            if tpl_depths and brace_depth == tpl_depths[-1]:
                tpl_depths.pop()
                quote = "`"
        elif ch == ";" and not tpl_depths:
            saw_semi = True
        i += 1

    state["in_block"] = in_block
    state["quote"] = quote if quote == "`" else ""
    state["tpl_depths"] = tpl_depths
    state["brace_depth"] = brace_depth
    return opens, closes, saw_semi


def _find_brace_block_end(lines: List[str], start_idx: int) -> int:
    seen_open = False
    n = len(lines)
    state: Dict[str, Any] = {"in_block": False, "quote": "", "tpl_depths": [], "brace_depth": 0}
    for idx in range(start_idx, min(n, start_idx + 1500)):
        opens, _, saw_semi = _scan_brace_tokens(lines[idx], state)
        if opens > 0:
            seen_open = True
        if seen_open and int(state["brace_depth"]) <= 0:
            return idx + 1
        if not seen_open and saw_semi and idx >= start_idx + 1:
            return idx + 1
    return min(n, start_idx + 1)


def _format_py_args(args: ast.arguments) -> str:
    parts = [a.arg for a in args.posonlyargs]
    if parts:
        parts.append("/")
    parts.extend(a.arg for a in args.args)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    parts.extend(a.arg for a in args.kwonlyargs)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    joined = ", ".join(parts)
    return joined[:76] + ("..." if len(joined) > 76 else "")


def _outline_python(source: str) -> List[Dict[str, Any]]:
    tree = ast.parse(source)
    symbols: List[Dict[str, Any]] = []

    def _node_start(node: ast.AST) -> int:
        decs = getattr(node, "decorator_list", None) or []
        lines = [int(getattr(node, "lineno", 1) or 1)]
        lines.extend(int(getattr(d, "lineno", lines[0]) or lines[0]) for d in decs)
        return min(lines)

    def _visit_body(nodes: List[ast.stmt], parent: str = "") -> None:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
                sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
                qname = f"{parent}.{node.name}" if parent else node.name
                s_ln = _node_start(node)
                symbols.append(
                    {
                        "kind": "class",
                        "name": node.name,
                        "qualified_name": qname,
                        "parent": parent,
                        "signature": sig[:100],
                        "start_line": s_ln,
                        "end_line": int(getattr(node, "end_lineno", node.lineno)),
                    }
                )
                _visit_body(node.body, parent=qname)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                arg_txt = _format_py_args(node.args)
                qname = f"{parent}.{node.name}" if parent else node.name
                s_ln = _node_start(node)
                symbols.append(
                    {
                        "kind": "method" if parent else "function",
                        "name": node.name,
                        "qualified_name": qname,
                        "parent": parent,
                        "signature": f"{prefix} {qname}({arg_txt})"[:110],
                        "start_line": s_ln,
                        "end_line": int(getattr(node, "end_lineno", node.lineno)),
                    }
                )

    _visit_body(tree.body)
    return symbols


def _outline_markdown(lines: List[str]) -> List[Dict[str, Any]]:
    headings: List[Tuple[int, int, str]] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        m_fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if m_fence:
            marker = m_fence.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped[len(marker) :].strip() == "":
                fence_char = ""
                fence_len = 0
                continue
        if fence_char:
            continue
        m = re.match(r"^(#{1,4})\s+(.+?)\s*$", line)
        if m:
            headings.append((idx, len(m.group(1)), m.group(2).strip()))

    symbols: List[Dict[str, Any]] = []
    total = len(lines)
    for pos, (start_ln, level, title) in enumerate(headings):
        end_ln = total
        for next_ln, next_lvl, _ in headings[pos + 1 :]:
            if next_lvl <= level:
                end_ln = next_ln - 1
                break
        symbols.append(
            {
                "kind": f"h{level}",
                "name": title,
                "qualified_name": title,
                "parent": "",
                "signature": f"{'#' * level} {title}"[:100],
                "start_line": start_ln,
                "end_line": max(start_ln, end_ln),
            }
        )
    return symbols


def _outline_brace_lang(lines: List[str], lang: str) -> List[Dict[str, Any]]:
    symbols: List[Dict[str, Any]] = []
    n = len(lines)
    in_block_comment = False
    for idx in range(n):
        line = lines[idx]
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue
        if not stripped or stripped.startswith(("//", "*", "#")):
            continue

        m = _C_LIKE_DECL_RE.match(line)
        if m:
            if m.group(1) and m.group(2):
                kind, name = m.group(1), m.group(2)
                end_ln = _find_brace_block_end(lines, idx)
                symbols.append(
                    {
                        "kind": kind,
                        "name": name,
                        "qualified_name": name,
                        "parent": "",
                        "signature": f"{kind} {name}",
                        "start_line": idx + 1,
                        "end_line": end_ln,
                    }
                )
                continue
            fn_name = m.group(3) or m.group(5)
            fn_args = (m.group(4) or m.group(6) or m.group(7) or "").strip()
            if fn_name:
                end_ln = _find_brace_block_end(lines, idx)
                symbols.append(
                    {
                        "kind": "function",
                        "name": fn_name,
                        "qualified_name": fn_name,
                        "parent": "",
                        "signature": f"{fn_name}({fn_args[:60]})",
                        "start_line": idx + 1,
                        "end_line": end_ln,
                    }
                )
                continue

        if lang in ("c", "cpp", "java", "csharp"):
            mc = _C_FUNC_RE.match(line)
            if mc:
                fname = mc.group(1)
                base_name = fname.split("::")[-1]
                if base_name in _C_CONTROL_WORDS:
                    continue
                # Ensure this is a definition (brace on this or next line), not a call/prototype.
                has_brace = "{" in line or (idx + 1 < n and lines[idx + 1].lstrip().startswith("{"))
                if has_brace and not stripped.endswith(";"):
                    end_ln = _find_brace_block_end(lines, idx)
                    symbols.append(
                        {
                            "kind": "function",
                            "name": base_name,
                            "qualified_name": fname,
                            "parent": "",
                            "signature": f"{fname}({mc.group(2).strip()[:60]})",
                            "start_line": idx + 1,
                            "end_line": end_ln,
                        }
                    )
    return symbols


def code_outline(path: Path, max_symbols: int = 100) -> Dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        return {"ok": False, "reason": "not_found", "error": f"File not found: {target}"}
    try:
        size_bytes = target.stat().st_size
    except OSError as exc:
        return {"ok": False, "reason": "os_error", "error": str(exc)}
    if size_bytes > MAX_AST_READ_BYTES:
        return {
            "ok": False,
            "reason": "oversized",
            "error": f"File exceeds {MAX_AST_READ_BYTES // (1024 * 1024)} MiB AST read limit ({size_bytes:,} bytes).",
        }
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "reason": "os_error", "error": str(exc)}

    lines = raw.splitlines()
    lang = _EXT_LANG.get(target.suffix.lower(), "text")
    symbols: List[Dict[str, Any]] = []
    if lang == "python":
        try:
            symbols = _outline_python(raw)
        except SyntaxError:
            symbols = _outline_brace_lang(lines, "text")
    elif lang == "markdown":
        symbols = _outline_markdown(lines)
    else:
        symbols = _outline_brace_lang(lines, lang)

    truncated = len(symbols) > max_symbols
    shown = symbols[: max(1, int(max_symbols))]

    est_full = _est_tokens(raw)
    out_lines = [f"# Outline: {target.name} ({len(lines)} lines, {lang}, ~{est_full:,} tok full)"]
    for sym in shown:
        indent = "  " if sym.get("parent") else ""
        out_lines.append(f"L{sym['start_line']}-L{sym['end_line']:<4} {indent}{sym['signature']}")
    if truncated:
        out_lines.append(f"... (+{len(symbols) - len(shown)} more symbols omitted)")
    if not shown:
        out_lines.append("(No top-level symbols detected; use bounded read_file if needed.)")

    outline_text = "\n".join(out_lines)
    est_outline = _est_tokens(outline_text)
    saved_pct = round(max(0.0, (1.0 - est_outline / max(1, est_full)) * 100.0), 1)
    return {
        "ok": True,
        "path": str(target),
        "language": lang,
        "total_lines": len(lines),
        "symbol_count": len(symbols),
        "truncated": truncated,
        "est_full_tokens": est_full,
        "est_outline_tokens": est_outline,
        "saved_pct": saved_pct,
        "symbols": shown,
        "text": outline_text,
    }


def _collect_import_block(raw_lines: List[str], limit_line: int) -> List[str]:
    imp_lines: List[str] = []
    scan_end = min(120, max(0, limit_line))
    idx = 0
    while idx < scan_end and len(imp_lines) < 35:
        ln = raw_lines[idx]
        if _IMPORT_LINE_RE.match(ln):
            imp_lines.append(f"{idx + 1}: {ln}")
            balance = (ln.count("(") - ln.count(")")) + (ln.count("{") - ln.count("}"))
            while balance > 0 and idx + 1 < scan_end and len(imp_lines) < 35:
                idx += 1
                cont = raw_lines[idx]
                imp_lines.append(f"{idx + 1}: {cont}")
                balance += (cont.count("(") - cont.count(")")) + (cont.count("{") - cont.count("}"))
        idx += 1
    return imp_lines


def read_symbol(
    path: Path,
    symbol: str,
    include_imports: bool = True,
    max_lines: int = 220,
) -> Dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        return {"ok": False, "reason": "not_found", "error": f"File not found: {target}"}
    query = (symbol or "").strip()
    if not query:
        return {"ok": False, "reason": "invalid_query", "error": "Symbol name is required."}

    outline = code_outline(target, max_symbols=5000)
    if not outline.get("ok"):
        return outline

    symbols: List[Dict[str, Any]] = outline["symbols"]
    qlow = query.lower()
    exact_q = [s for s in symbols if str(s["qualified_name"]).lower() == qlow]
    exact_n = [s for s in symbols if str(s["name"]).lower() == qlow]
    matches = exact_q or exact_n or [s for s in symbols if qlow in str(s["qualified_name"]).lower()]

    if not matches:
        sample = ", ".join(s["qualified_name"] for s in symbols[:12])
        reason = "truncated" if bool(outline.get("truncated", False)) else "not_found"
        return {
            "ok": False,
            "reason": reason,
            "error": f"Symbol '{query}' not found in {target.name} ({reason}). Available: {sample}",
        }

    picked = matches[0]
    raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    start_ln = max(1, int(picked["start_line"]))
    end_ln = min(len(raw_lines), int(picked["end_line"]))
    capped = False
    if (end_ln - start_ln + 1) > max_lines:
        end_ln = start_ln + max(10, int(max_lines)) - 1
        capped = True

    parts: List[str] = [
        f"# Symbol: {picked['qualified_name']} ({target.name}:L{start_ln}-L{end_ln})"
    ]
    if len(matches) > 1:
        others = ", ".join(f"{m['qualified_name']}(L{m['start_line']})" for m in matches[1:5])
        parts.append(f"# Other matches: {others}")

    if include_imports and start_ln > 1:
        imp_lines = _collect_import_block(raw_lines, start_ln - 1)
        if imp_lines:
            parts.append("## Imports")
            parts.extend(imp_lines)

    parts.append("## Body")
    for ln_no in range(start_ln, end_ln + 1):
        parts.append(f"{ln_no}: {raw_lines[ln_no - 1]}")
    if capped:
        parts.append(f"... [capped at {max_lines} lines; full symbol ends at L{picked['end_line']}]")

    body_text = "\n".join(parts)
    est_full = int(outline["est_full_tokens"])
    est_slice = _est_tokens(body_text)
    return {
        "ok": True,
        "path": str(target),
        "symbol": picked["qualified_name"],
        "start_line": start_ln,
        "end_line": end_ln,
        "full_end_line": int(picked["end_line"]),
        "capped": capped,
        "est_full_tokens": est_full,
        "est_slice_tokens": est_slice,
        "saved_tokens": max(0, est_full - est_slice),
        "text": body_text,
    }


_SKELETON_SKIP_FILES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "hud_snapshot.json",
    "hud_settings.json",
    "filter_events.jsonl",
    "hook_events.jsonl",
    ".DS_Store",
    "Thumbs.db",
}
_SKELETON_SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".svg",
    ".pyc", ".pyo", ".so", ".dll", ".exe", ".bin", ".o", ".obj", ".a",
    ".zip", ".tar", ".gz", ".7z", ".whl", ".pdf", ".mp4", ".mp3", ".wav",
    ".log", ".tmp", ".bak", ".map",
}


def build_repo_skeleton(
    workspace_path: Path,
    max_depth: int = 3,
    max_entries: int = 70,
) -> Dict[str, Any]:
    root = Path(workspace_path)
    if not root.is_dir():
        return {"ok": False, "text": "", "est_tokens": 0, "entry_count": 0}

    stack = detect_workspace_stack(root)
    lines: List[str] = [f"# Static Workspace Skeleton: {root.name} ({stack})"]

    def _list_filtered(cur: Path) -> List[Path]:
        try:
            raw = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return []
        kept: List[Path] = []
        for child in raw:
            name = child.name
            if child.is_dir():
                if name in _SKIP_DIRS or name.endswith(".egg-info"):
                    continue
                if name.startswith(".") and name not in (".agents", ".github"):
                    continue
                kept.append(child)
            else:
                if name in _SKELETON_SKIP_FILES or child.suffix.lower() in _SKELETON_SKIP_EXTS:
                    continue
                kept.append(child)
        return kept

    # Level-by-level (BFS) allocation so the first top-level directory never monopolizes the cap.
    selected: Dict[Path, List[Path]] = {}
    queue: List[Tuple[Path, int]] = [(root, 1)]
    count = 0
    truncated = False

    while queue:
        cur, depth = queue.pop(0)
        if depth > max_depth:
            continue
        children = _list_filtered(cur)
        chosen: List[Path] = []
        for child in children:
            if count >= max_entries:
                truncated = True
                break
            chosen.append(child)
            count += 1
            if child.is_dir() and depth < max_depth:
                queue.append((child, depth + 1))
        if chosen:
            selected[cur] = chosen
        if count >= max_entries:
            if queue:
                truncated = True
            break

    def _emit(cur: Path, depth: int) -> None:
        indent = "  " * (depth - 1)
        for child in selected.get(cur, []):
            if child.is_dir():
                lines.append(f"{indent}{child.name}/")
                _emit(child, depth + 1)
            else:
                lines.append(f"{indent}{child.name}")

    _emit(root, 1)
    if truncated:
        lines.append(f"... (capped at {max_entries} entries)")

    text = "\n".join(lines)
    return {
        "ok": True,
        "workspace": str(root),
        "stack": stack,
        "entry_count": count,
        "est_tokens": _est_tokens(text),
        "text": text,
    }
