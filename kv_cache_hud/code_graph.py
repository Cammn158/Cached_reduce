from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .ast_reader import _SKIP_DIRS
from .customization_scanner import detect_workspace_stack
from .hook_ipc import resolve_data_dir

_GRAPH_EXTS: Dict[str, str] = {
    ".py": "python",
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
    ".hpp": "cpp",
    ".ino": "cpp",
    ".go": "go",
    ".rs": "rust",
    ".cs": "csharp",
}

_TEST_FILE_RE = re.compile(
    r"(?:(?:^|/)test_[^/]+|_test\.[^.]+$|\.test\.[^.]+$|\.spec\.[^.]+$|/tests?/|/__tests__/)",
    re.IGNORECASE,
)

_LANG_GROUPS: Dict[str, str] = {
    "python": "python",
    "javascript": "js_ts",
    "typescript": "js_ts",
    "c": "c_cpp",
    "cpp": "c_cpp",
    "go": "go",
    "rust": "rust",
    "csharp": "csharp",
}

_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[^'"]+?\s+from\s+)?|require\s*\(\s*|export\s+[^'"]+?\s+from\s+)['"]([^'"]+)['"]"""
)
_C_INCLUDE_RE = re.compile(r'^\s*#include\s+"([^"]+)"', re.MULTILINE)
_GO_SINGLE_IMPORT_RE = re.compile(r'^\s*import\s+(?:[A-Za-z_.]\w*\s+)?"([^"]+)"\s*(?://.*)?$')
_GO_BLOCK_START_RE = re.compile(r'^\s*import\s*\(')
_GO_BLOCK_ENTRY_RE = re.compile(r'^\s*(?:[A-Za-z_.]\w*\s+)?"([^"]+)"')
_RS_USE_RE = re.compile(r"^\s*(?:pub\s+)?(?:use|mod)\s+([A-Za-z0-9_:]+)", re.MULTILINE)
_CS_USING_RE = re.compile(
    r"^\s*(?:global\s+)?using\s+(?:static\s+)?(?:[A-Za-z_]\w*\s*=\s*)?([A-Za-z_][\w.]*)\s*;",
    re.MULTILINE,
)

_GENERIC_DEF_RES: Dict[str, List[re.Pattern[str]]] = {
    "javascript": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"),
    ],
    "typescript": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*[<(]"),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|type)\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"),
    ],
    "c": [re.compile(r"^(?:[A-Za-z_][\w\s\*]+?)\s+([A-Za-z_]\w*)\s*\([^;]*\)\s*\{?")],
    "cpp": [
        re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_]\w*)"),
        re.compile(r"^(?:[A-Za-z_][\w:<>\s\*&]+?)\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\([^;]*\)\s*(?:const\s*)?\{?"),
    ],
    "go": [
        re.compile(r"^func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\("),
        re.compile(r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"),
    ],
    "rust": [
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"),
    ],
    "csharp": [
        re.compile(r"^\s*(?:public|private|protected|internal)\s+(?:static\s+)?(?:class|interface|struct|record)\s+([A-Za-z_]\w*)"),
    ],
}

_CALL_TOKEN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\s*\(")
_CALL_STOPWORDS = {
    "if", "for", "while", "switch", "catch", "return", "super", "print", "len",
    "str", "int", "float", "bool", "dict", "list", "set", "tuple", "range",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "enumerate",
    "sorted", "min", "max", "sum", "any", "all", "zip", "map", "filter", "open",
    "type", "Path", "ValueError", "TypeError", "RuntimeError", "KeyError", "OSError",
    "require", "import", "console", "Array", "Object", "String", "Number", "Boolean",
    "Promise", "Date", "Math", "JSON", "Error", "sizeof", "typeof", "assert",
}

_GRAPH_SCHEMA_VERSION = 2
_MAX_FILES_DEFAULT = 600
_MAX_FILE_BYTES = 512_000
_ZERO_LLM_NOTE = "No external LLM API calls; static AST/regex local parse & index latency reported."


def _est_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def _is_test_relpath(rel_posix: str) -> bool:
    return bool(_TEST_FILE_RE.search(rel_posix.lstrip("/")))


def _cache_file_for_workspace(workspace: Path, data_dir: Optional[Path] = None) -> Path:
    resolved_dir = resolve_data_dir(data_dir)
    norm = str(workspace.resolve()).replace("\\", "/").lower()
    digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]
    return resolved_dir / "code_graphs" / f"graph_{digest}.json"


def _load_cached_graph(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("schema_version") == _GRAPH_SCHEMA_VERSION:
            return raw
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_cached_graph(path: Path, payload: Dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except OSError:
                if attempt < 3:
                    time.sleep(0.01 * (attempt + 1))
    except OSError:
        pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _py_node_start(node: ast.AST) -> int:
    decs = getattr(node, "decorator_list", None) or []
    lines = [int(getattr(node, "lineno", 1) or 1)]
    lines.extend(int(getattr(d, "lineno", lines[0]) or lines[0]) for d in decs)
    return min(lines)


def _extract_go_imports(source: str) -> List[str]:
    imports: List[str] = []
    in_block = False
    for line in source.splitlines():
        if in_block:
            if ")" in line:
                before_close = line.split(")", 1)[0]
                m_entry = _GO_BLOCK_ENTRY_RE.match(before_close)
                if m_entry:
                    imports.append(m_entry.group(1))
                in_block = False
                continue
            m_entry = _GO_BLOCK_ENTRY_RE.match(line)
            if m_entry:
                imports.append(m_entry.group(1))
            continue
        if _GO_BLOCK_START_RE.match(line):
            if ")" in line:
                inside = line.split("(", 1)[1].split(")", 1)[0]
                m_entry = _GO_BLOCK_ENTRY_RE.match(inside)
                if m_entry:
                    imports.append(m_entry.group(1))
            else:
                in_block = True
            continue
        m_single = _GO_SINGLE_IMPORT_RE.match(line)
        if m_single:
            imports.append(m_single.group(1))
    return imports


def _parse_python_file(source: str) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]], bool]:
    symbols: List[Dict[str, Any]] = []
    imports: List[str] = []
    calls: List[Dict[str, Any]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return symbols, imports, calls, True

    seen_imports: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name and alias.name not in seen_imports:
                    seen_imports.add(alias.name)
                    imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * int(node.level or 0)) + (node.module or "")
            if mod and mod not in seen_imports:
                seen_imports.add(mod)
                imports.append(mod)
            for alias in node.names:
                if alias.name and alias.name != "*":
                    full_imp = f"{mod}.{alias.name}" if mod and not mod.endswith(".") else f"{mod}{alias.name}"
                    if full_imp and full_imp not in seen_imports:
                        seen_imports.add(full_imp)
                        imports.append(full_imp)

    def _collect_calls(body_nodes: Iterable[ast.AST], caller_name: str) -> None:
        seen_local: Set[Tuple[str, int]] = set()
        for sub in body_nodes:
            for inner in ast.walk(sub):
                if isinstance(inner, ast.Call):
                    callee = ""
                    if isinstance(inner.func, ast.Name):
                        callee = inner.func.id
                    elif isinstance(inner.func, ast.Attribute):
                        callee = inner.func.attr
                    if callee and len(callee) >= 3 and callee not in _CALL_STOPWORDS:
                        ln = int(getattr(inner, "lineno", 0) or 0)
                        key = (callee, ln)
                        if key not in seen_local:
                            seen_local.add(key)
                            calls.append({"caller": caller_name, "callee": callee, "line": ln})

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(
                {
                    "name": node.name,
                    "qname": node.name,
                    "kind": "function",
                    "line": _py_node_start(node),
                    "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                    "provenance": "ast_exact",
                }
            )
            _collect_calls(node.body, node.name)
        elif isinstance(node, ast.ClassDef):
            symbols.append(
                {
                    "name": node.name,
                    "qname": node.name,
                    "kind": "class",
                    "line": _py_node_start(node),
                    "end_line": int(getattr(node, "end_lineno", node.lineno) or node.lineno),
                    "provenance": "ast_exact",
                }
            )
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{node.name}.{child.name}"
                    symbols.append(
                        {
                            "name": child.name,
                            "qname": qname,
                            "kind": "method",
                            "line": _py_node_start(child),
                            "end_line": int(getattr(child, "end_lineno", child.lineno) or child.lineno),
                            "provenance": "ast_exact",
                        }
                    )
                    _collect_calls(child.body, qname)

    return symbols[:120], imports[:80], calls[:300], False


def _parse_generic_file(source: str, lang: str) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]], bool]:
    symbols: List[Dict[str, Any]] = []
    imports: List[str] = []
    calls: List[Dict[str, Any]] = []

    if lang in ("javascript", "typescript"):
        imports.extend(_JS_IMPORT_RE.findall(source))
    elif lang in ("c", "cpp"):
        imports.extend(_C_INCLUDE_RE.findall(source))
    elif lang == "go":
        imports.extend(_extract_go_imports(source))
    elif lang == "rust":
        imports.extend(_RS_USE_RE.findall(source))
    elif lang == "csharp":
        imports.extend(_CS_USING_RE.findall(source))

    patterns = _GENERIC_DEF_RES.get(lang, [])
    lines = source.splitlines()
    current_sym = "<module>"
    seen_calls: Set[Tuple[str, str]] = set()
    in_block_comment = False

    for idx, line in enumerate(lines, start=1):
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
        matched_def = False
        for pat in patterns:
            m = pat.match(line)
            if m:
                name = m.group(1)
                if name and name not in _CALL_STOPWORDS:
                    symbols.append(
                        {
                            "name": name,
                            "qname": name,
                            "kind": "symbol",
                            "line": idx,
                            "end_line": idx,
                            "provenance": "regex_heuristic",
                        }
                    )
                    current_sym = name
                    matched_def = True
                    break
        if matched_def:
            continue
        for cm in _CALL_TOKEN_RE.finditer(line):
            callee = cm.group(1)
            if callee in _CALL_STOPWORDS or callee == current_sym:
                continue
            pair = (current_sym, callee)
            if pair not in seen_calls:
                seen_calls.add(pair)
                calls.append({"caller": current_sym, "callee": callee, "line": idx})
                if len(calls) >= 240:
                    break

    return symbols[:120], imports[:80], calls[:240], False


def _scan_single_file(abs_path: Path, rel_posix: str, lang: str, st_mtime_ns: int, st_size: int) -> Dict[str, Any]:
    try:
        source = abs_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {
            "rel": rel_posix,
            "lang": lang,
            "mtime_ns": st_mtime_ns,
            "size": st_size,
            "is_test": _is_test_relpath(rel_posix),
            "read_failed": True,
            "parse_failed": False,
            "symbols": [],
            "imports": [],
            "calls": [],
        }
    if lang == "python":
        symbols, imports, calls, parse_failed = _parse_python_file(source)
    else:
        symbols, imports, calls, parse_failed = _parse_generic_file(source, lang)
    return {
        "rel": rel_posix,
        "lang": lang,
        "mtime_ns": st_mtime_ns,
        "size": st_size,
        "is_test": _is_test_relpath(rel_posix),
        "read_failed": False,
        "parse_failed": bool(parse_failed),
        "symbols": symbols,
        "imports": imports,
        "calls": calls,
    }


def _discover_code_files(
    workspace: Path,
    max_files: int = _MAX_FILES_DEFAULT,
) -> Tuple[List[Tuple[Path, str, str]], Dict[str, Any]]:
    found: List[Tuple[Path, str, str]] = []
    skipped_oversized = 0
    skipped_unsupported = 0
    limit_truncated = False
    visited_dirs: Set[Tuple[int, int]] = set()

    try:
        root_st = workspace.stat()
        if getattr(root_st, "st_ino", 0):
            visited_dirs.add((int(root_st.st_dev), int(root_st.st_ino)))
    except OSError:
        pass

    queue: List[Path] = [workspace]
    while queue:
        if len(found) >= max_files:
            limit_truncated = True
            break
        cur = queue.pop(0)
        try:
            children = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            continue
        for child in children:
            name = child.name
            if child.is_symlink():
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                if name in _SKIP_DIRS or name.endswith(".egg-info") or name.startswith("."):
                    continue
                try:
                    dst = child.stat()
                    ino = int(getattr(dst, "st_ino", 0) or 0)
                    dev = int(getattr(dst, "st_dev", 0) or 0)
                    if ino and (dev, ino) in visited_dirs:
                        continue
                    if ino:
                        visited_dirs.add((dev, ino))
                except OSError:
                    continue
                queue.append(child)
            else:
                lang = _GRAPH_EXTS.get(child.suffix.lower())
                if not lang:
                    skipped_unsupported += 1
                    continue
                try:
                    if child.stat().st_size > _MAX_FILE_BYTES:
                        skipped_oversized += 1
                        continue
                except OSError:
                    continue
                if len(found) >= max_files:
                    limit_truncated = True
                    break
                rel = child.relative_to(workspace).as_posix()
                found.append((child, rel, lang))
        if limit_truncated:
            break

    discovered_total = len(found) + skipped_oversized + skipped_unsupported
    return found, {
        "discovered_files": discovered_total,
        "skipped_oversized": skipped_oversized,
        "skipped_unsupported": skipped_unsupported,
        "limit_truncated": limit_truncated,
    }


def _build_module_lookup(files_map: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    by_module: Dict[str, List[str]] = defaultdict(list)
    by_stem: Dict[str, List[str]] = defaultdict(list)

    def _add_mod(key: str, rel: str, front: bool = False) -> None:
        bucket = by_module[key]
        if rel not in bucket:
            if front:
                bucket.insert(0, rel)
            else:
                bucket.append(rel)

    for rel in sorted(files_map.keys()):
        p = Path(rel)
        no_ext = rel[: -len(p.suffix)] if p.suffix else rel
        dotted = no_ext.replace("/", ".")
        _add_mod(rel, rel, front=True)
        _add_mod(no_ext, rel)
        _add_mod(dotted, rel)
        if p.name == "__init__.py" and "/" in rel:
            pkg = rel.rsplit("/", 1)[0].replace("/", ".")
            _add_mod(pkg, rel, front=True)
        if p.stem in ("index", "mod") and "/" in rel:
            _add_mod(rel.rsplit("/", 1)[0], rel)
        if len(p.stem) >= 3 and p.stem not in ("index", "__init__", "main", "utils", "types", "config"):
            if rel not in by_stem[p.stem]:
                by_stem[p.stem].append(rel)
    return dict(by_module), dict(by_stem)


def _compatible_lang(src_lang: str, dst_lang: str) -> bool:
    if not src_lang or not dst_lang:
        return True
    return _LANG_GROUPS.get(src_lang, src_lang) == _LANG_GROUPS.get(dst_lang, dst_lang)


def _resolve_import_target(
    src_rel: str,
    src_lang: str,
    raw_imp: str,
    by_module: Dict[str, List[str]],
    by_stem: Dict[str, List[str]],
    files_map: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    imp = (raw_imp or "").strip()
    if not imp:
        return None

    def _pick(cands: Optional[List[str]]) -> Optional[str]:
        if not cands:
            return None
        compat = [c for c in cands if c != src_rel and _compatible_lang(src_lang, str(files_map.get(c, {}).get("lang", "")))]
        return compat[0] if compat else None

    # Python relative import (.foo, ..bar)
    if imp.startswith(".") and "/" not in imp:
        dots = len(imp) - len(imp.lstrip("."))
        tail = imp[dots:]
        parts = src_rel.split("/")[:-1]
        up = max(0, dots - 1)
        base_parts = parts[: len(parts) - up] if up <= len(parts) else []
        cand_parts = base_parts + ([p for p in tail.split(".") if p] if tail else [])
        cand_mod = ".".join(cand_parts)
        picked = _pick(by_module.get(cand_mod))
        if picked:
            return picked
        if len(cand_parts) > 1:
            parent_mod = ".".join(cand_parts[:-1])
            picked = _pick(by_module.get(parent_mod))
            if picked:
                return picked
        return None

    # Relative JS/TS/C path (./foo, ../bar/baz) or C local include ("foo.h")
    if imp.startswith(("./", "../")):
        src_dir = Path(src_rel).parent
        norm = os.path.normpath(str(src_dir / imp)).replace("\\", "/")
        return _pick(by_module.get(norm))

    # Exact path/module match first (preserves foo.h vs foo.c!)
    picked = _pick(by_module.get(imp))
    if picked:
        return picked

    if src_lang in ("c", "cpp"):
        src_dir = Path(src_rel).parent
        norm_rel = os.path.normpath(str(src_dir / imp)).replace("\\", "/")
        picked = _pick(by_module.get(norm_rel))
        if picked:
            return picked
        if "/" in imp:
            picked = _pick(by_module.get(imp.rsplit("/", 1)[-1]))
            if picked:
                return picked

    # Strip trailing symbol name (from pkg.mod import Symbol -> pkg.mod)
    if "." in imp:
        parent = imp.rsplit(".", 1)[0]
        picked = _pick(by_module.get(parent))
        if picked:
            return picked

    if src_lang == "csharp":
        ns_parts = [p.lower() for p in imp.split(".") if p]
        for start_idx in range(len(ns_parts)):
            sub_path = "/".join(ns_parts[start_idx:])
            if len(sub_path) < 3:
                continue
            ns_matches = [
                rel
                for rel, rec in sorted(files_map.items())
                if _compatible_lang(src_lang, str(rec.get("lang", "")))
                and rel != src_rel
                and (rel.lower().startswith(sub_path + "/") or f"/{sub_path}/" in rel.lower())
            ]
            if len(ns_matches) == 1:
                return ns_matches[0]

    tail_name = imp.replace("::", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    stem_cands = [
        c
        for c in (by_stem.get(tail_name) or [])
        if c != src_rel and _compatible_lang(src_lang, str(files_map.get(c, {}).get("lang", "")))
    ]
    if len(stem_cands) == 1:
        return stem_cands[0]
    return None


def build_or_update_graph(
    workspace_path: Path,
    data_dir: Optional[Path] = None,
    max_files: int = _MAX_FILES_DEFAULT,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    root = Path(workspace_path)
    if not root.is_dir():
        return {"ok": False, "error": f"Workspace not found: {root}"}

    cache_path = _cache_file_for_workspace(root, data_dir=data_dir)
    cached = _load_cached_graph(cache_path)
    prev_files: Dict[str, Dict[str, Any]] = cached.get("files") if isinstance(cached.get("files"), dict) else {}

    discovered, scan_stats = _discover_code_files(root, max_files=max_files)
    files_map: Dict[str, Dict[str, Any]] = {}
    reused = 0
    reparsed = 0
    parse_failed_count = 0

    for abs_p, rel, lang in discovered:
        try:
            st = abs_p.stat()
        except OSError:
            continue
        old = prev_files.get(rel)
        if (
            isinstance(old, dict)
            and not old.get("read_failed", False)
            and old.get("mtime_ns") == st.st_mtime_ns
            and old.get("size") == st.st_size
            and old.get("lang") == lang
        ):
            rec = old
            reused += 1
        else:
            rec = _scan_single_file(abs_p, rel, lang, st.st_mtime_ns, st.st_size)
            reparsed += 1
        files_map[rel] = rec
        if rec.get("parse_failed") or rec.get("read_failed"):
            parse_failed_count += 1

    # Recompute edges & centrality from cached file records.
    by_module, by_stem = _build_module_lookup(files_map)
    sym_defs: Dict[str, List[Tuple[str, str, int, str]]] = defaultdict(list)
    for rel, rec in files_map.items():
        rlang = str(rec.get("lang") or "")
        for s in rec.get("symbols") or []:
            sname = str(s.get("name") or "")
            if len(sname) >= 3 and not sname.startswith("__"):
                sym_defs[sname].append((rel, str(s.get("qname") or sname), int(s.get("line") or 1), rlang))

    file_imports: Dict[str, List[str]] = defaultdict(list)
    file_imported_by: Dict[str, List[str]] = defaultdict(list)
    symbol_callers: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    edge_count = 0

    for rel, rec in files_map.items():
        src_lang = str(rec.get("lang") or "")
        seen_targets: Set[str] = set()
        for raw_imp in rec.get("imports") or []:
            tgt = _resolve_import_target(rel, src_lang, str(raw_imp), by_module, by_stem, files_map)
            if tgt and tgt != rel and tgt not in seen_targets:
                seen_targets.add(tgt)
                file_imports[rel].append(tgt)
                file_imported_by[tgt].append(rel)
                edge_count += 1

        for call in rec.get("calls") or []:
            callee = str(call.get("callee") or "")
            defs = sym_defs.get(callee)
            if not defs:
                continue
            compat_defs = [d for d in defs if _compatible_lang(src_lang, d[3]) and d[0] != rel]
            if not compat_defs:
                continue
            imported_defs = [d for d in compat_defs if d[0] in seen_targets]
            if imported_defs:
                conf = "ast_exact" if src_lang == "python" else "regex_heuristic"
                chosen = imported_defs
            elif len(compat_defs) == 1:
                conf = "name_match_heuristic"
                chosen = compat_defs
            else:
                continue
            for def_rel, def_qname, _, _ in chosen[:4]:
                target_key = f"{def_rel}::{def_qname}"
                symbol_callers[target_key].append(
                    {
                        "file": rel,
                        "caller": str(call.get("caller") or "<module>"),
                        "line": int(call.get("line") or 1),
                        "is_test": bool(rec.get("is_test", False)),
                        "confidence": conf,
                    }
                )

    # Persist cache only on full, non-partial scans and strip any transient read_failed records.
    is_partial_scan = (max_files < _MAX_FILES_DEFAULT) or bool(scan_stats["limit_truncated"])
    if not is_partial_scan and (reparsed > 0 or len(files_map) != len(prev_files) or not cache_path.is_file()):
        cacheable_files = {r: rec for r, rec in files_map.items() if not rec.get("read_failed", False)}
        _save_cached_graph(
            cache_path,
            {
                "schema_version": _GRAPH_SCHEMA_VERSION,
                "workspace": str(root.resolve()),
                "updated_ts": time.time(),
                "files": cacheable_files,
            },
        )

    # Community clustering by top-level/package bucket + internal connectivity.
    clusters: Dict[str, List[str]] = defaultdict(list)
    for rel in files_map:
        parts = rel.split("/")
        if len(parts) >= 3:
            bucket = f"{parts[0]}/{parts[1]}"
        elif len(parts) == 2:
            bucket = parts[0]
        else:
            bucket = "(root)"
        clusters[bucket].append(rel)

    in_deg = {rel: len(file_imported_by.get(rel, [])) for rel in files_map}
    god_nodes = sorted(
        (
            {
                "file": rel,
                "in_degree": deg,
                "out_degree": len(file_imports.get(rel, [])),
                "symbols": len(files_map[rel].get("symbols") or []),
                "is_test": bool(files_map[rel].get("is_test", False)),
            }
            for rel, deg in in_deg.items()
            if not files_map[rel].get("is_test", False)
        ),
        key=lambda x: (x["in_degree"], x["symbols"], x["out_degree"]),
        reverse=True,
    )

    cluster_summaries = []
    for cname, members in clusters.items():
        non_test = [m for m in members if not files_map[m].get("is_test", False)]
        ranked = sorted(non_test or members, key=lambda m: (in_deg.get(m, 0), len(files_map[m].get("symbols") or [])), reverse=True)
        cluster_summaries.append(
            {
                "cluster": cname,
                "file_count": len(members),
                "test_count": len(members) - len(non_test),
                "top_files": ranked[:3],
                "total_in_degree": sum(in_deg.get(m, 0) for m in members),
            }
        )
    cluster_summaries.sort(key=lambda c: (c["total_in_degree"], c["file_count"]), reverse=True)

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    coverage = {
        "discovered_files": scan_stats["discovered_files"],
        "indexed_files": len(files_map),
        "skipped_oversized": scan_stats["skipped_oversized"],
        "skipped_unsupported": scan_stats["skipped_unsupported"],
        "parse_failed": parse_failed_count,
        "limit_truncated": bool(scan_stats["limit_truncated"]),
        "index_latency_ms": latency_ms,
        "zero_llm_note": _ZERO_LLM_NOTE,
    }
    return {
        "ok": True,
        "workspace": str(root),
        "stack": detect_workspace_stack(root),
        "file_count": len(files_map),
        "symbol_count": sum(len(r.get("symbols") or []) for r in files_map.values()),
        "edge_count": edge_count,
        "reused_cached_files": reused,
        "reparsed_files": reparsed,
        "coverage": coverage,
        "files": files_map,
        "file_imports": dict(file_imports),
        "file_imported_by": dict(file_imported_by),
        "symbol_callers": dict(symbol_callers),
        "god_nodes": god_nodes,
        "clusters": cluster_summaries,
    }


def render_graph_map(
    workspace_path: Path,
    data_dir: Optional[Path] = None,
    max_nodes: int = 10,
    max_clusters: int = 8,
) -> Dict[str, Any]:
    g = build_or_update_graph(workspace_path, data_dir=data_dir)
    if not g.get("ok"):
        return g

    cov = g["coverage"]
    root_name = Path(workspace_path).name
    lines = [
        (
            f"# Code Graph Map: {root_name} ({g['stack']}) — {g['file_count']} files, "
            f"{g['symbol_count']} symbols, {g['edge_count']} import edges "
            f"(no external LLM calls · {cov['index_latency_ms']} ms)"
        ),
        "",
        "## Module Clusters",
    ]
    for cl in g["clusters"][:max_clusters]:
        tops = ", ".join(Path(f).name for f in cl["top_files"])
        test_note = f", {cl['test_count']} tests" if cl["test_count"] else ""
        lines.append(f"- `{cl['cluster']}/` ({cl['file_count']} files{test_note}): {tops}")

    gods = [n for n in g["god_nodes"] if n["in_degree"] > 0][:max_nodes]
    if not gods:
        gods = g["god_nodes"][:max_nodes]
    if gods:
        lines.extend(["", "## God Nodes (Highest Fan-In)"])
        for n in gods:
            lines.append(
                f"- `{n['file']}` — imported_by={n['in_degree']}, imports={n['out_degree']}, symbols={n['symbols']}"
            )
    if cov["limit_truncated"] or cov["parse_failed"] > 0 or cov["skipped_oversized"] > 0:
        lines.extend(
            [
                "",
                (
                    f"> Coverage note: indexed={cov['indexed_files']}, truncated={cov['limit_truncated']}, "
                    f"skipped_oversized={cov['skipped_oversized']}, parse_failed={cov['parse_failed']}."
                ),
            ]
        )

    text = "\n".join(lines)
    return {
        "ok": True,
        "workspace": g["workspace"],
        "stack": g["stack"],
        "file_count": g["file_count"],
        "symbol_count": g["symbol_count"],
        "edge_count": g["edge_count"],
        "reused_cached_files": g["reused_cached_files"],
        "reparsed_files": g["reparsed_files"],
        "coverage": cov,
        "clusters": g["clusters"][:max_clusters],
        "god_nodes": gods,
        "est_tokens": _est_tokens(text),
        "text": text,
    }


def query_graph_impact(
    workspace_path: Path,
    target: str,
    data_dir: Optional[Path] = None,
    max_hops: int = 2,
    max_items: int = 15,
) -> Dict[str, Any]:
    raw_target = (target or "").strip()
    if not raw_target:
        return {"ok": False, "error": "Missing target file or symbol name."}

    g = build_or_update_graph(workspace_path, data_dir=data_dir)
    if not g.get("ok"):
        return g

    root = Path(workspace_path).resolve()
    files_map: Dict[str, Dict[str, Any]] = g["files"]
    file_imports: Dict[str, List[str]] = g["file_imports"]
    file_imported_by: Dict[str, List[str]] = g["file_imported_by"]
    symbol_callers: Dict[str, List[Dict[str, Any]]] = g["symbol_callers"]
    cov: Dict[str, Any] = g["coverage"]

    # Try matching target as file path first.
    norm_t = raw_target.replace("\\", "/")
    try:
        p = Path(raw_target)
        if p.is_absolute():
            norm_t = p.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        pass

    matched_file: Optional[str] = None
    matched_symbols: List[Tuple[str, str, int]] = []

    if norm_t in files_map:
        matched_file = norm_t
    else:
        low_t = norm_t.lower().lstrip("./")
        for rel in sorted(files_map.keys()):
            if rel.lower() == low_t or rel.lower().endswith("/" + low_t) or Path(rel).name.lower() == low_t:
                matched_file = rel
                break

    # If not a file, match by symbol name or Class.method across ALL files.
    if matched_file is None:
        low_sym = raw_target.lower()
        for rel in sorted(files_map.keys()):
            rec = files_map[rel]
            for s in rec.get("symbols") or []:
                sname = str(s.get("name") or "")
                qname = str(s.get("qname") or sname)
                if qname.lower() == low_sym or sname.lower() == low_sym:
                    matched_symbols.append((rel, qname, int(s.get("line") or 1)))
        if matched_symbols:
            matched_file = matched_symbols[0][0]

    if matched_file is None:
        return {
            "ok": False,
            "coverage": cov,
            "error": f"No file or symbol matching '{raw_target}' found in {root.name} ({g['file_count']} files indexed).",
        }

    # BFS dependents (importers) seeded from ALL matched files up to max_hops.
    seed_files = list(dict.fromkeys([r for r, _, _ in matched_symbols])) if matched_symbols else [matched_file]
    hops = max(1, min(int(max_hops), 3))
    dep_hops: Dict[str, int] = {}
    bfs_q: List[Tuple[str, int]] = [(sf, 0) for sf in seed_files]
    visited: Set[str] = set(seed_files)
    while bfs_q:
        cur_f, d = bfs_q.pop(0)
        if d >= hops:
            continue
        for parent_f in file_imported_by.get(cur_f, []):
            if parent_f not in visited:
                visited.add(parent_f)
                dep_hops[parent_f] = d + 1
                bfs_q.append((parent_f, d + 1))

    related_tests = sorted(f for f, _ in dep_hops.items() if files_map.get(f, {}).get("is_test", False))
    non_test_deps = [
        {"file": f, "hop": h}
        for f, h in sorted(dep_hops.items(), key=lambda kv: (kv[1], kv[0]))
        if not files_map.get(f, {}).get("is_test", False)
    ][:max_items]

    direct_deps_all: List[str] = []
    for sf in seed_files:
        for imp in file_imports.get(sf, []):
            if imp not in direct_deps_all:
                direct_deps_all.append(imp)
    direct_deps = direct_deps_all[:max_items]

    # Collect symbol-level callers across ALL matched symbols (or ALL symbols of matched_file, no [:12] cap).
    sym_caller_rows: List[Dict[str, Any]] = []
    target_sym_keys: List[str] = []
    if matched_symbols:
        target_sym_keys = [f"{r}::{q}" for r, q, _ in matched_symbols]
    else:
        for s in (files_map[matched_file].get("symbols") or []):
            target_sym_keys.append(f"{matched_file}::{s.get('qname') or s.get('name')}")

    seen_call_rows: Set[Tuple[str, str, str, int]] = set()
    for skey in target_sym_keys:
        tgt_rel, tgt_sym = skey.split("::", 1)
        for c in symbol_callers.get(skey, []):
            row_key = (tgt_sym, c["file"], c["caller"], c["line"])
            if row_key not in seen_call_rows:
                seen_call_rows.add(row_key)
                sym_caller_rows.append({"target_file": tgt_rel, "target_symbol": tgt_sym, **c})
                if c.get("is_test") and c["file"] not in related_tests:
                    related_tests.append(c["file"])

    sym_caller_rows = sym_caller_rows[:max_items]
    related_tests = sorted(set(related_tests))[:max_items]

    header_target = (
        f"{matched_symbols[0][1]} ({matched_symbols[0][0]}:L{matched_symbols[0][2]})"
        if matched_symbols
        else matched_file
    )
    lines = [f"# Impact Analysis: `{header_target}`"]
    if len(seed_files) > 1:
        lines.append(f"- Matched across {len(seed_files)} files: {', '.join(f'`{sf}`' for sf in seed_files[:6])}")
    if sym_caller_rows:
        lines.append("## Direct Symbol Callers")
        for c in sym_caller_rows[:10]:
            conf = c.get("confidence", "heuristic")
            lines.append(f"- `{c['file']}:L{c['line']}` (`{c['caller']}`) -> `{c['target_symbol']}` [{conf}]")
    if non_test_deps:
        lines.append(f"## Dependent Modules (Graph <= {hops} hops)")
        for d in non_test_deps[:10]:
            lines.append(f"- hop-{d['hop']}: `{d['file']}`")
    if direct_deps:
        lines.append("## Direct Dependencies (Imports)")
        lines.append("- " + ", ".join(f"`{d}`" for d in direct_deps[:10]))
    if related_tests:
        lines.append("## Related Tests (Run Targeted)")
        for t in related_tests[:8]:
            lines.append(f"- `{t}`")

    incomplete = bool(cov["limit_truncated"] or cov["parse_failed"] > 0 or cov["skipped_oversized"] > 0)
    if len(lines) == 1:
        if incomplete:
            lines.append(
                f"- Scan incomplete (truncated={cov['limit_truncated']}, parse_failed={cov['parse_failed']}, "
                f"skipped_oversized={cov['skipped_oversized']}); cannot confirm isolation — run targeted text search and tests."
            )
        else:
            lines.append("- No internal importers or static callers observed in indexed files.")

    text = "\n".join(lines)
    return {
        "ok": True,
        "target": raw_target,
        "matched_file": matched_file,
        "matched_symbols": [{"file": r, "symbol": q, "line": ln} for r, q, ln in matched_symbols[:10]],
        "symbol_callers": sym_caller_rows,
        "dependents": non_test_deps,
        "dependencies": direct_deps,
        "related_tests": related_tests,
        "coverage": cov,
        "est_tokens": _est_tokens(text),
        "text": text,
    }
